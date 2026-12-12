// 5-role ModelProfile management tab & inline editor for #/configs.
import { api } from "../core/api.js";
import { notify } from "../core/dom.js";
import { escapeHTML, shortFp } from "../core/format.js";
import { state } from "../core/state.js";

function buildDefaultModelRoles(modProfiles) {
  if (modProfiles[0]?.roles) return structuredClone(modProfiles[0].roles);
  const cfg = state.settings?.subjects?.agent_memory?.config || {};
  const defaultModel = cfg.model || state.settings?.default_model || "";
  const defaultUrl = cfg.endpoint || state.settings?.default_endpoint || "https://api.example.com/v1";
  const defaultMaxTokens = Number(cfg.max_tokens) || 65536;
  return {
    memory_llm: { model: defaultModel, base_url: defaultUrl, api_key_env: "CONSOLE_DEFAULT_API_KEY", max_tokens: defaultMaxTokens, temperature: 0, rpm: 45 },
    qa_llm: { model: defaultModel, base_url: defaultUrl, api_key_env: "CONSOLE_DEFAULT_API_KEY", max_tokens: defaultMaxTokens, temperature: 0, rpm: 45 },
    judge_llm: { model: defaultModel, base_url: defaultUrl, api_key_env: "CONSOLE_DEFAULT_API_KEY", max_tokens: defaultMaxTokens, temperature: 0, rpm: 45 },
    embedding: { model: "bge-m3:567m", base_url: "http://127.0.0.1:11434/v1", api_key_env: "", dimensions: 1024, max_batch: 64 },
    reranker: { enabled: false, model: "", base_url: "", api_key_env: "", dialect: "cohere" },
  };
}

export function openModelProfileEditor(existing, ctx) {
  const { editorSlot, gen, getModProfiles, setModProfiles, refreshTabCounts, rerender } = ctx;
  const isEdit = Boolean(existing);
  const r = existing?.roles || buildDefaultModelRoles(getModProfiles());
  let mpDirty = false;
  state.activeFormDirtyCheck = () => mpDirty;

  editorSlot.innerHTML = `<section class="panel">
    <div class="rowhead">
      <h2>${isEdit ? "编辑模型预设" : "新建模型预设"}</h2>
      <div class="actions">
        <button type="button" id="mp-sync-main">问答 &amp; Judge 同步主模型</button>
        <button type="button" id="mp-ed-cancel">取消</button>
      </div>
    </div>
    <form id="mp-ed-form">
      <div class="form-row-desc">
        <label>预设名称<input type="text" id="mp-name" required value="${escapeHTML(existing?.name || "")}" placeholder="如 DeepSeek + Qwen Judge" /></label>
        <label>说明<input type="text" id="mp-desc" value="${escapeHTML(existing?.description || "")}" placeholder="可选，说明模型用途或评测对比维度" /></label>
        <label class="switch-inline wb-check-slot"><span class="memory-switch"><input type="checkbox" role="switch" id="mp-def" ${existing?.is_default ? "checked" : ""} /><span aria-hidden="true"></span></span>设为默认模型预设</label>
      </div>
      <fieldset class="wb-fieldset wb-mt-12"><legend>写入 / 抽取 LLM（memory_llm）</legend>
        <div class="mp-role-grid-3">
          <label>Model<input type="text" id="mp-c-model" required value="${escapeHTML(r.memory_llm?.model || "")}" /></label>
          <label>Base URL<input type="url" id="mp-c-url" required value="${escapeHTML(r.memory_llm?.base_url || "")}" placeholder="https://api.example.com/v1" /></label>
          <label>Key 环境变量名<input type="text" id="mp-c-env" value="${escapeHTML(r.memory_llm?.api_key_env || "")}" placeholder="CONSOLE_DEFAULT_API_KEY" /></label>
        </div>
        <div class="mp-role-grid-3">
          <label>max_tokens<input type="number" id="mp-c-max" value="${r.memory_llm?.max_tokens ?? 65536}" /></label>
          <label>RPM（限流）<input type="number" id="mp-c-rpm" value="${r.memory_llm?.rpm ?? 45}" /></label>
          <label>Temperature<input type="number" id="mp-c-temp" step="0.05" min="0" max="2" value="${r.memory_llm?.temperature ?? 0}" /></label>
        </div>
      </fieldset>
      <fieldset class="wb-fieldset"><legend>问答 LLM（qa_llm）</legend>
        <div class="mp-role-grid-3">
          <label>Model<input type="text" id="mp-q-model" required value="${escapeHTML(r.qa_llm?.model || "")}" /></label>
          <label>Base URL<input type="url" id="mp-q-url" required value="${escapeHTML(r.qa_llm?.base_url || "")}" placeholder="https://api.example.com/v1" /></label>
          <label>Key 环境变量名<input type="text" id="mp-q-env" value="${escapeHTML(r.qa_llm?.api_key_env || "")}" /></label>
        </div>
        <div class="mp-role-grid-3">
          <label>max_tokens<input type="number" id="mp-q-max" value="${r.qa_llm?.max_tokens ?? 65536}" /></label>
          <label>RPM（限流）<input type="number" id="mp-q-rpm" value="${r.qa_llm?.rpm ?? 45}" /></label>
          <label>Temperature<input type="number" id="mp-q-temp" step="0.05" min="0" max="2" value="${r.qa_llm?.temperature ?? 0}" /></label>
        </div>
      </fieldset>
      <fieldset class="wb-fieldset"><legend>判分 Judge LLM（judge_llm · 独立指纹追踪）</legend>
        <div class="mp-role-grid-3">
          <label>Model<input type="text" id="mp-j-model" required value="${escapeHTML(r.judge_llm?.model || "")}" /></label>
          <label>Base URL<input type="url" id="mp-j-url" required value="${escapeHTML(r.judge_llm?.base_url || "")}" placeholder="https://api.example.com/v1" /></label>
          <label>Key 环境变量名<input type="text" id="mp-j-env" value="${escapeHTML(r.judge_llm?.api_key_env || "")}" /></label>
        </div>
        <div class="mp-role-grid-3">
          <label>max_tokens<input type="number" id="mp-j-max" value="${r.judge_llm?.max_tokens ?? 65536}" /></label>
          <label>RPM（限流）<input type="number" id="mp-j-rpm" value="${r.judge_llm?.rpm ?? 45}" /></label>
          <label>Temperature<input type="number" id="mp-j-temp" step="0.05" min="0" max="2" value="${r.judge_llm?.temperature ?? 0}" /></label>
        </div>
      </fieldset>
      <fieldset class="wb-fieldset"><legend>Embedding 向量模型</legend>
        <div class="mp-role-grid-4">
          <label>Model<input type="text" id="mp-e-model" required value="${escapeHTML(r.embedding?.model || "")}" /></label>
          <label>Base URL<input type="url" id="mp-e-url" required value="${escapeHTML(r.embedding?.base_url || "")}" /></label>
          <label>向量维度<input type="number" id="mp-e-dim" value="${r.embedding?.dimensions ?? 1024}" /></label>
          <label>Key 环境变量名<input type="text" id="mp-e-env" value="${escapeHTML(r.embedding?.api_key_env || "")}" /></label>
        </div>
      </fieldset>
      <fieldset class="wb-fieldset"><legend>外部 Reranker（可选）</legend>
        <div class="mp-rerank-grid">
          <label class="switch-inline wb-check-slot"><span class="memory-switch"><input type="checkbox" role="switch" id="mp-r-en" ${r.reranker?.enabled ? "checked" : ""} /><span aria-hidden="true"></span></span>启用外部精排</label>
          <label>Model<input type="text" id="mp-r-model" value="${escapeHTML(r.reranker?.model || "")}" /></label>
          <label>Base URL<input type="text" id="mp-r-url" value="${escapeHTML(r.reranker?.base_url || "")}" /></label>
          <label>协议<select id="mp-r-dialect"><option value="cohere" ${r.reranker?.dialect !== "dashscope" ? "selected" : ""}>cohere</option><option value="dashscope" ${r.reranker?.dialect === "dashscope" ? "selected" : ""}>dashscope</option></select></label>
          <label>Key 环境变量名<input type="text" id="mp-r-env" value="${escapeHTML(r.reranker?.api_key_env || "")}" /></label>
        </div>
      </fieldset>
      <div class="wb-form-footer">
        <button type="submit" class="primary" id="mp-ed-submit">保存模型预设</button>
        <button type="button" id="mp-ed-cancel-foot">取消</button>
        <span id="mp-ed-err" class="error-inline" role="alert"></span>
      </div>
    </form>
  </section>`;

  const mpForm = document.getElementById("mp-ed-form");
  mpForm.addEventListener("input", () => { mpDirty = true; });
  mpForm.addEventListener("change", () => { mpDirty = true; });
  const closeMpEditor = () => { state.activeFormDirtyCheck = null; editorSlot.innerHTML = ""; };
  document.getElementById("mp-ed-cancel").onclick = closeMpEditor;
  document.getElementById("mp-ed-cancel-foot").onclick = closeMpEditor;
  document.getElementById("mp-sync-main").onclick = () => {
    mpDirty = true;
    for (const suffix of ["model", "url", "env", "max", "rpm", "temp"]) {
      const val = document.getElementById(`mp-c-${suffix}`).value;
      document.getElementById(`mp-q-${suffix}`).value = val;
      document.getElementById(`mp-j-${suffix}`).value = val;
    }
    notify("已同步主模型配置到问答与 Judge");
  };

  mpForm.onsubmit = async (ev) => {
    ev.preventDefault();
    const errEl = document.getElementById("mp-ed-err");
    const subBtn = document.getElementById("mp-ed-submit");
    errEl.textContent = "";
    subBtn.disabled = true;
    try {
      const mergeRole = (prev, patch) => ({ ...(prev && typeof prev === "object" ? prev : {}), ...patch });
      const readLlm = (p, prev) =>
        mergeRole(prev, {
          model: document.getElementById(`mp-${p}-model`).value.trim(),
          base_url: document.getElementById(`mp-${p}-url`).value.trim(),
          api_key_env: document.getElementById(`mp-${p}-env`).value.trim(),
          max_tokens: Number(document.getElementById(`mp-${p}-max`).value) || 65536,
          temperature: Number(document.getElementById(`mp-${p}-temp`).value || 0),
          rpm: Number(document.getElementById(`mp-${p}-rpm`).value) || 45,
        });
      const rolesOut = {
        memory_llm: readLlm("c", r.memory_llm),
        qa_llm: readLlm("q", r.qa_llm),
        judge_llm: readLlm("j", r.judge_llm),
        embedding: mergeRole(r.embedding, {
          model: document.getElementById("mp-e-model").value.trim(),
          base_url: document.getElementById("mp-e-url").value.trim(),
          api_key_env: document.getElementById("mp-e-env").value.trim(),
          dimensions: Number(document.getElementById("mp-e-dim").value) || 1024,
          max_batch: r.embedding?.max_batch ?? 64,
        }),
        reranker: mergeRole(r.reranker, {
          enabled: document.getElementById("mp-r-en").checked,
          model: document.getElementById("mp-r-model").value.trim(),
          base_url: document.getElementById("mp-r-url").value.trim(),
          api_key_env: document.getElementById("mp-r-env").value.trim(),
          dialect: document.getElementById("mp-r-dialect").value,
        }),
      };
      if (r.rewrite_llm && typeof r.rewrite_llm === "object") rolesOut.rewrite_llm = structuredClone(r.rewrite_llm);
      const payload = {
        name: document.getElementById("mp-name").value.trim(),
        description: document.getElementById("mp-desc").value.trim(),
        is_default: document.getElementById("mp-def").checked,
        roles: rolesOut,
      };
      await api(isEdit ? `/api/model-profiles/${encodeURIComponent(existing.id)}` : "/api/model-profiles", payload);
      if (gen !== state.generation) return;
      state.activeFormDirtyCheck = null;
      notify("模型预设已保存");
      editorSlot.innerHTML = "";
      const fresh = (await api("/api/model-profiles")).profiles || [];
      if (gen !== state.generation) return;
      setModProfiles(fresh);
      refreshTabCounts();
      rerender();
    } catch (e) {
      errEl.textContent = e.message;
    } finally {
      subBtn.disabled = false;
    }
  };
  editorSlot.scrollIntoView({ behavior: "smooth", block: "start" });
}

export function renderModelProfilesTab({ bodyEl, editorSlot, gen, getModProfiles, setModProfiles, refreshTabCounts }) {
  const modProfiles = getModProfiles();
  const rows = modProfiles
    .map((m) => {
      const r = m.roles || {};
      return `<tr>
        <td><strong>${escapeHTML(m.name)}</strong>${m.is_default ? '<span class="source-tag scheduled">默认</span>' : ""}${m.description ? `<small>${escapeHTML(m.description)}</small>` : ""}</td>
        <td data-field="写入"><code>${escapeHTML(r.memory_llm?.model || "")}</code><small>${escapeHTML(r.memory_llm?.base_url || "")}</small></td>
        <td data-field="问答" class="col-fit"><code>${escapeHTML(r.qa_llm?.model || "")}</code></td>
        <td data-field="判分" class="col-fit"><code>${escapeHTML(r.judge_llm?.model || "")}</code><small>FP ${escapeHTML(shortFp(m.judge_model_fingerprint))}</small></td>
        <td data-field="向量" class="col-fit"><code>${escapeHTML(r.embedding?.model || "")}</code><small>${r.embedding?.dimensions || 1024}d</small></td>
        <td data-field="重排" class="col-fit">${r.reranker?.enabled ? `<code>${escapeHTML(r.reranker.model)}</code>` : '<span class="muted">关闭</span>'}</td>
        <td class="col-fit col-actions">
          <div class="task-links">
            <button type="button" class="link-btn mp-edit" data-id="${escapeHTML(m.id)}">编辑</button>
            <button type="button" class="link-btn danger-link mp-del" data-id="${escapeHTML(m.id)}">删除</button>
          </div>
        </td>
      </tr>`;
    })
    .join("");

  bodyEl.innerHTML = `<section class="panel">
    <div class="rowhead">
      <h2>模型预设（5 角色独立托管 · 严禁落盘明文 Key）</h2>
      <button type="button" class="primary" id="mp-new-btn">+ 新建模型预设</button>
    </div>
    <div class="tablewrap"><table class="profile-cards">
      <thead><tr><th>预设名称</th><th>写入 / 抽取 LLM</th><th class="col-fit">问答 LLM</th><th class="col-fit">判分 Judge LLM</th><th class="col-fit">Embedding</th><th class="col-fit">Reranker</th><th class="col-fit col-actions">操作</th></tr></thead>
      <tbody>${rows || '<tr><td colspan="7" class="wb-empty-cell">暂无模型预设</td></tr>'}</tbody>
    </table></div>
  </section>`;

  const rerender = () => renderModelProfilesTab({ bodyEl, editorSlot, gen, getModProfiles, setModProfiles, refreshTabCounts });
  const editorCtx = { editorSlot, gen, getModProfiles, setModProfiles, refreshTabCounts, rerender };
  document.getElementById("mp-new-btn").onclick = () => openModelProfileEditor(null, editorCtx);
  bodyEl.querySelectorAll(".mp-edit").forEach((b) => {
    b.onclick = () => {
      const found = getModProfiles().find((x) => x.id === b.dataset.id);
      if (found) openModelProfileEditor(found, editorCtx);
    };
  });
  bodyEl.querySelectorAll(".mp-del").forEach((b) => {
    b.onclick = async () => {
      const found = getModProfiles().find((x) => x.id === b.dataset.id);
      if (!window.confirm(`确认删除模型预设「${found?.name || b.dataset.id}」？`)) return;
      b.disabled = true;
      try {
        await api(`/api/model-profiles/${encodeURIComponent(b.dataset.id)}/delete`, {});
        if (gen !== state.generation) return;
        notify("已删除模型预设");
        const fresh = (await api("/api/model-profiles")).profiles || [];
        if (gen !== state.generation) return;
        setModProfiles(fresh);
        refreshTabCounts();
        rerender();
      } catch (e) {
        b.disabled = false;
        notify(e.message);
      }
    };
  });
}
