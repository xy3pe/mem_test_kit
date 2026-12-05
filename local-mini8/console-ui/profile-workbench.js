/* Orthogonal Profile Workbench: #/launch (4-dimension launcher) & #/profiles (System & Model Profiles + Config Diff). */

const SUBJECT_LABELS = {
  agent_memory: "Agent Memory",
  resurface: "Resurface",
  mnemotree: "mnemotree",
};

function shortFp(fp) {
  return fp ? String(fp).slice(0, 8) : "—";
}

function summarizeMethod(prof) {
  const m = prof.method || {};
  if (prof.subject_id === "agent_memory") {
    if (m.base_preset || m.feature_packs) {
      const packs = (m.feature_packs || []).join(", ") || "默认";
      return `${m.engine || "in_memory"} · ${m.base_preset || "baseline"} · [${packs}] · Top ${prof.cutoff}`;
    }
    if (m.sdk_profile) {
      return `${m.engine || "in_memory"} · SDK 画布 · ${m.access_mode || "sdk"} · Top ${prof.cutoff}`;
    }
    return `${m.engine || "in_memory"} · infer=${m.infer ? "开" : "关"} · ${m.classifier || "keyword"} · Top ${prof.cutoff}`;
  }
  const sp = m.system_params || {};
  return Object.entries(sp)
    .slice(0, 4)
    .map(([k, v]) => `${k}=${v}`)
    .join(" · ") + ` · Top ${prof.cutoff}`;
}

async function renderProfileDiffModal(container, diffDoc, escapeHTML) {
  const rows = (diffDoc.changes || [])
    .map((c) => {
      const cls = c.kind === "added" ? "diff-added" : c.kind === "removed" ? "diff-removed" : "diff-changed";
      return `<tr class="${cls}"><td><code>${escapeHTML(c.path)}</code></td><td>${escapeHTML(c.kind)}</td><td><code>${escapeHTML(JSON.stringify(c.base))}</code></td><td><code>${escapeHTML(JSON.stringify(c.head))}</code></td></tr>`;
    })
    .join("");
  container.innerHTML = `<section class="panel profile-diff-panel">
    <div class="rowhead">
      <h2>方案配置差异（Config Diff）</h2>
      <div class="actions"><button type="button" id="close-profile-diff">关闭</button></div>
    </div>
    <p class="help">
      基线：<strong>${escapeHTML(diffDoc.base_label)}</strong> <code>${escapeHTML(shortFp(diffDoc.base_fingerprint))}</code>
      → 对照：<strong>${escapeHTML(diffDoc.head_label)}</strong> <code>${escapeHTML(shortFp(diffDoc.head_fingerprint))}</code>
      （共 ${diffDoc.change_count} 项差异）
    </p>
    ${diffDoc.same
      ? '<p class="muted">两份记忆方案的纯方法配置完全一致（仅名称/描述或例行标签不同）。</p>'
      : `<div class="tablewrap"><table><thead><tr><th>配置路径</th><th>变更</th><th>基线值</th><th>对照值</th></tr></thead><tbody>${rows}</tbody></table></div>`}
  </section>`;
  const closeBtn = container.querySelector("#close-profile-diff");
  if (closeBtn) closeBtn.onclick = () => { container.innerHTML = ""; };
}

async function launchPage(gen, query) {
  const [spRes, mpRes] = await Promise.all([
    api("/api/system-profiles"),
    api("/api/model-profiles"),
  ]);
  if (gen !== generation) return;
  const sysProfiles = spRes.profiles || [];
  const modProfiles = mpRes.profiles || [];
  const params = new URLSearchParams(query || "");
  const preselectedIds = new Set((params.get("profiles") || "").split(",").filter(Boolean));
  if (!preselectedIds.size && sysProfiles.length) {
    preselectedIds.add(sysProfiles[0].id);
  }
  const defaultMp = modProfiles.find((m) => m.is_default) || modProfiles[0];
  const sampleCatalog = settings?.samples || {};
  const presetSample = params.get("sample") || "mini";
  const initialQueryIds = (params.get("query_ids") || "").split(",").map((s) => s.trim()).filter(Boolean);
  const evalSetId = params.get("eval_set_id") || "";

  const profileCards = sysProfiles
    .map((p) => {
      const checked = preselectedIds.has(p.id) ? "checked" : "";
      const routineTag = p.daily_routine ? '<span class="source-tag routine">例行</span>' : "";
      return `<label class="launch-profile-card">
        <input type="checkbox" name="launch_profile" value="${escapeHTML(p.id)}" ${checked} />
        <div class="launch-profile-body">
          <div class="launch-profile-title">
            <strong>${escapeHTML(p.name)}</strong>
            <span class="badge">${escapeHTML(SUBJECT_LABELS[p.subject_id] || p.subject_id)}</span>
            ${routineTag}
            <code title="纯方法指纹">${escapeHTML(shortFp(p.config_fingerprint))}</code>
            <small>v${p.revision || 1}</small>
          </div>
          <div class="help">${escapeHTML(summarizeMethod(p))}</div>
        </div>
      </label>`;
    })
    .join("");

  const modelOptions = modProfiles
    .map((m) => `<option value="${escapeHTML(m.id)}" ${defaultMp && m.id === defaultMp.id ? "selected" : ""}>${escapeHTML(m.name)} (${escapeHTML(m.roles?.construction_llm?.model || "")})</option>`)
    .join("");

  const sampleButtons = Object.entries(sampleCatalog)
    .map(([key, info]) => `<option value="${escapeHTML(key)}" ${key === presetSample ? "selected" : ""}>${escapeHTML(info.label)}（${info.count} 题）</option>`)
    .join("");

  main.innerHTML =
    header(
      "发起评测",
      "四维正交组合：代码来源 × 记忆方案（单选跑单任务 / 多选自动以套件对比）× 评测题集 × 模型预设与运行参数。",
      `<a class="btn" href="#/profiles">管理方案与模型预设</a>`,
    ) +
    `<form id="launch-form" class="launch-grid">
      <section class="panel">
        <div class="rowhead"><h2>1. 代码来源（SUT）</h2><span class="help">仅作用于 Agent Memory 方案</span></div>
        <div class="sut-mode-row">
          <label><input type="radio" name="launch_sut_mode" value="official" checked /> 官方 mem2.0（<code>${escapeHTML((settings?.revision || "").slice(0, 12) || "默认")}</code>）</label>
          <label><input type="radio" name="launch_sut_mode" value="custom" /> Fork 分支 / MR 链接</label>
        </div>
        <div id="launch-sut-custom" hidden>
          <div class="form-row">
            <label>仓库地址（可选，留空用官方仓）<input type="text" id="launch-sut-repo" placeholder="https://gitcode.com/openJiuwen/agent-memory.git" /></label>
            <label>分支 / MR 号或链接<input type="text" id="launch-sut-ref" placeholder="如 feat/xxx 或 !559" /></label>
          </div>
          <div class="actions">
            <button type="button" id="launch-verify-ref">校验分支 / MR</button>
            <span id="launch-ref-status" class="help" role="status"></span>
          </div>
        </div>
      </section>

      <section class="panel">
        <div class="rowhead">
          <h2>2. 记忆方案（System Profiles）</h2>
          <span id="launch-mode-badge" class="badge">单任务</span>
        </div>
        <div class="launch-profile-list">${profileCards || '<p class="muted">暂无记忆方案，请先前往 <a href="#/profiles">方案库</a> 创建。</p>'}</div>
      </section>

      <section class="panel">
        <div class="rowhead"><h2>3. 评测题集（Eval Set）</h2></div>
        <div class="form-row">
          <label>题集模式
            <select id="launch-sample-mode">
              <option value="preset" ${initialQueryIds.length || evalSetId ? "" : "selected"}>标准预设题集</option>
              <option value="targeted" ${initialQueryIds.length || evalSetId ? "selected" : ""}>定向题单（Query IDs）</option>
            </select>
          </label>
          <label id="launch-preset-wrap" ${initialQueryIds.length || evalSetId ? "hidden" : ""}>预设档位
            <select id="launch-sample-preset">${sampleButtons}</select>
          </label>
        </div>
        <div id="launch-targeted-wrap" ${initialQueryIds.length || evalSetId ? "" : "hidden"}>
          <label>题目 ID 列表（逗号或换行分隔）
            <textarea id="launch-query-ids" rows="3" placeholder="粘贴题目 query_id，或从报告/Diff 页面一键带入">${escapeHTML(initialQueryIds.join("\n"))}</textarea>
          </label>
          <div class="actions">
            <button type="button" id="launch-preview-targeted">预估题量与对话历史数</button>
            <span id="launch-targeted-summary" class="help" role="status"></span>
          </div>
        </div>
      </section>

      <section class="panel">
        <div class="rowhead"><h2>4. 模型预设与运行参数</h2></div>
        <div class="form-row">
          <label>模型预设（Model Profile）
            <select id="launch-model-profile">${modelOptions}</select>
          </label>
          <label>任务名覆写（可选，仅单任务生效）
            <input type="text" id="launch-name" placeholder="留空沿用所选记忆方案名" />
          </label>
        </div>
        <div id="launch-model-summary" class="help"></div>
        <details class="runtime-fold">
          <summary>运行与存储参数（默认：shared_ro 只读复用共享缓存 · ephemeral-docker 临时隔离容器）</summary>
          <div class="form-row">
            <label>缓存目录策略
              <select id="launch-cache-scope">
                <option value="shared_ro" selected>复用日评共享缓存（只读，推荐）</option>
                <option value="isolated">任务独立缓存</option>
                <option value="shared">复用日评共享缓存（读写）</option>
              </select>
            </label>
            <label>存储后端模式
              <select id="launch-backend-mode">
                <option value="ephemeral-docker" selected>独立临时容器（ephemeral-docker）</option>
                <option value="external">本机外部端口（external）</option>
              </select>
            </label>
            <label>并发 Workers<input type="number" id="launch-workers" value="5" min="1" max="40" /></label>
            <label>截止时间（套件可选，HH:MM）<input type="text" id="launch-deadline" placeholder="如 08:00，留空不限时" /></label>
          </div>
          <div class="form-row">
            <label>临时主模型 API Key（可选，不落盘）<input type="password" id="launch-api-key" autocomplete="off" placeholder="留空使用模型预设绑定的服务端环境变量" /></label>
            <label>临时精排 API Key（可选，不落盘）<input type="password" id="launch-rerank-key" autocomplete="off" /></label>
          </div>
        </details>
        <div id="launch-sweep-slot"></div>
        <div class="actions" style="margin-top:14px">
          <button type="submit" class="primary" id="launch-submit">立即发起评测</button>
          <span id="launch-error" class="error-inline" role="alert"></span>
        </div>
      </section>
    </form>`;

  const form = document.getElementById("launch-form");
  const modeBadge = document.getElementById("launch-mode-badge");
  const submitBtn = document.getElementById("launch-submit");
  const errEl = document.getElementById("launch-error");
  const mpSelect = document.getElementById("launch-model-profile");
  const mpSummary = document.getElementById("launch-model-summary");
  const sampleMode = document.getElementById("launch-sample-mode");
  const presetWrap = document.getElementById("launch-preset-wrap");
  const targetedWrap = document.getElementById("launch-targeted-wrap");
  const qidsInput = document.getElementById("launch-query-ids");
  const targetedSummary = document.getElementById("launch-targeted-summary");

  function selectedProfileIds() {
    return [...form.querySelectorAll('input[name="launch_profile"]:checked')].map((el) => el.value);
  }
  function updateModeBadge() {
    const ids = selectedProfileIds();
    if (ids.length <= 1) {
      modeBadge.textContent = ids.length === 1 ? "单任务模式" : "请至少选 1 个方案";
      submitBtn.textContent = "启动单任务评测";
    } else {
      modeBadge.textContent = `对比套件模式（${ids.length} 方案 → 自动汇总与 Diff）`;
      submitBtn.textContent = `启动 ${ids.length} 方案对比套件`;
    }
  }
  function updateModelSummary() {
    const mp = modProfiles.find((m) => m.id === mpSelect.value);
    if (!mp) { mpSummary.textContent = ""; return; }
    const r = mp.roles || {};
    mpSummary.innerHTML =
      `写入/抽取：<code>${escapeHTML(r.construction_llm?.model || "")}</code> · ` +
      `问答：<code>${escapeHTML(r.qa_llm?.model || "")}</code> · ` +
      `Judge：<code>${escapeHTML(r.judge_llm?.model || "")}</code> · ` +
      `Embedding：<code>${escapeHTML(r.embedding?.model || "")}</code>` +
      (r.reranker?.enabled ? ` · 精排：<code>${escapeHTML(r.reranker.model)}</code>` : "") +
      ` · 指纹 <code>SUT:${escapeHTML(shortFp(mp.sut_model_fingerprint))}</code> / <code>Judge:${escapeHTML(shortFp(mp.judge_model_fingerprint))}</code>`;
  }
  form.querySelectorAll('input[name="launch_profile"]').forEach((el) => {
    el.onchange = updateModeBadge;
  });
  form.querySelectorAll('input[name="launch_sut_mode"]').forEach((el) => {
    el.onchange = () => {
      document.getElementById("launch-sut-custom").hidden = el.value !== "custom" || !el.checked;
    };
  });
  sampleMode.onchange = () => {
    const isTargeted = sampleMode.value === "targeted";
    presetWrap.hidden = isTargeted;
    targetedWrap.hidden = !isTargeted;
  };
  mpSelect.onchange = updateModelSummary;
  updateModeBadge();
  updateModelSummary();

  document.getElementById("launch-verify-ref").onclick = async () => {
    const st = document.getElementById("launch-ref-status");
    st.textContent = "正在校验...";
    try {
      const res = await api("/api/daily/resolve-ref", {
        repo_url: document.getElementById("launch-sut-repo").value.trim(),
        ref: document.getElementById("launch-sut-ref").value.trim(),
      });
      st.textContent = `校验通过：${res.short_commit || res.commit || ""} (${res.ref || ""})`;
    } catch (e) {
      st.textContent = `校验失败：${e.message}`;
    }
  };

  async function previewTargeted() {
    const qids = qidsInput.value.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);
    if (!qids.length) {
      targetedSummary.textContent = "请输入至少一个 query_id。";
      return;
    }
    targetedSummary.textContent = "正在解析题单...";
    try {
      const res = await api("/api/eval-sets/preview", { query_ids: qids });
      const missingTxt = res.missing_ids?.length ? `（未找到 ${res.missing_ids.length} 题）` : "";
      targetedSummary.textContent = `命中 ${res.query_count} 题 / 涉及 ${res.history_count} 段对话历史${missingTxt}`;
    } catch (e) {
      targetedSummary.textContent = `预估失败：${e.message}`;
    }
  }
  document.getElementById("launch-preview-targeted").onclick = previewTargeted;

  if (evalSetId) {
    try {
      const es = await api(`/api/eval-sets/${encodeURIComponent(evalSetId)}`);
      if (Array.isArray(es.query_ids) && es.query_ids.length) {
        qidsInput.value = es.query_ids.join("\n");
        previewTargeted();
      }
    } catch (_) {
      /* ignore missing eval set */
    }
  } else if (initialQueryIds.length) {
    previewTargeted();
  }

  if (typeof window.mountSweepControls === "function") {
    window.mountSweepControls(document.getElementById("launch-sweep-slot"), {
      sysProfiles,
      selectedProfileIds,
    });
  }

  form.onsubmit = async (ev) => {
    ev.preventDefault();
    errEl.textContent = "";
    const pids = selectedProfileIds();
    if (!pids.length) {
      errEl.textContent = "请至少勾选一个记忆方案。";
      return;
    }
    let sampleSpec = document.getElementById("launch-sample-preset").value;
    if (sampleMode.value === "targeted") {
      const qids = qidsInput.value.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);
      if (!qids.length) {
        errEl.textContent = "定向题单至少需要 1 个 query_id。";
        return;
      }
      sampleSpec = { kind: "targeted", query_ids: qids };
    }
    const isCustomSut = form.querySelector('input[name="launch_sut_mode"]:checked')?.value === "custom";
    const sutSrc = isCustomSut
      ? {
          repo_url: document.getElementById("launch-sut-repo").value.trim(),
          ref: document.getElementById("launch-sut-ref").value.trim(),
        }
      : { repo_url: "", ref: "" };
    const payload = {
      profile_ids: pids,
      model_profile_id: mpSelect.value,
      sample: sampleSpec,
      sut_source: sutSrc,
      name: document.getElementById("launch-name").value.trim(),
      deadline_at: document.getElementById("launch-deadline").value.trim(),
      runtime: {
        cache_scope: document.getElementById("launch-cache-scope").value,
        backend_mode: document.getElementById("launch-backend-mode").value,
        workers: Number(document.getElementById("launch-workers").value) || 5,
      },
      service_keys: {
        api_key: document.getElementById("launch-api-key").value.trim(),
        reranker: document.getElementById("launch-rerank-key").value.trim(),
      },
    };
    if (typeof window.collectSweepPayload === "function") {
      const sw = window.collectSweepPayload();
      if (sw) payload.sweep = sw;
    }
    submitBtn.disabled = true;
    try {
      const res = await api("/api/launch", payload);
      if (res.mode === "single" && res.task?.id) {
        notify("单任务已启动");
        location.hash = `#/task/${res.task.id}`;
      } else if (res.mode === "suite" && res.batch?.batch_id) {
        notify("对比套件已启动");
        location.hash = `#/suite/${encodeURIComponent(res.batch.batch_id)}`;
      } else {
        location.hash = "#/tasks";
      }
    } catch (e) {
      errEl.textContent = e.message;
    } finally {
      submitBtn.disabled = false;
    }
  };
}

async function profilesPage(gen, query) {
  const [spRes, mpRes] = await Promise.all([
    api("/api/system-profiles"),
    api("/api/model-profiles"),
  ]);
  if (gen !== generation) return;
  let sysProfiles = spRes.profiles || [];
  let modProfiles = mpRes.profiles || [];
  const params = new URLSearchParams(query || "");
  let activeTab = params.get("tab") === "models" ? "models" : "system";
  const selectedForDiff = new Set();

  main.innerHTML =
    header(
      "方案与模型预设",
      "纯方法配置的记忆方案（System Profiles）与 5 角色模型预设（Model Profiles）独立托管、按指纹追踪版本。",
      `<a class="btn primary" href="#/launch">去发起评测 →</a>`,
    ) +
    `<div class="tabs-bar" role="tablist">
      <button type="button" class="tab-btn" data-ptab="system" aria-selected="${activeTab === "system"}">记忆方案（${sysProfiles.length}）</button>
      <button type="button" class="tab-btn" data-ptab="models" aria-selected="${activeTab === "models"}">模型预设（${modProfiles.length}）</button>
      <a class="tab-btn" href="#/configs">传统配置与草稿 ↗</a>
    </div>
    <div id="profiles-diff-slot"></div>
    <div id="profiles-body"></div>
    <div id="profiles-editor-slot"></div>`;

  const bodyEl = document.getElementById("profiles-body");
  const diffSlot = document.getElementById("profiles-diff-slot");
  const editorSlot = document.getElementById("profiles-editor-slot");

  function renderSystemTab() {
    const rows = sysProfiles
      .map((p) => {
        const checked = selectedForDiff.has(p.id) ? "checked" : "";
        return `<tr>
          <td><input type="checkbox" class="sp-diff-chk" value="${escapeHTML(p.id)}" ${checked} /></td>
          <td><strong>${escapeHTML(p.name)}</strong><div class="help">${escapeHTML(p.description || "")}</div></td>
          <td><span class="badge">${escapeHTML(SUBJECT_LABELS[p.subject_id] || p.subject_id)}</span></td>
          <td>${escapeHTML(summarizeMethod(p))}</td>
          <td><code>v${p.revision || 1}</code> · <code title="${escapeHTML(p.config_fingerprint)}">${escapeHTML(shortFp(p.config_fingerprint))}</code></td>
          <td>${p.daily_routine ? '<span class="source-tag routine">每日例行</span>' : '<span class="muted">实验方案</span>'}</td>
          <td class="col-actions">
            <a class="btn-sm" href="#/launch?profiles=${encodeURIComponent(p.id)}">发起</a>
            <button type="button" class="btn-sm sp-edit" data-id="${escapeHTML(p.id)}">编辑</button>
            <button type="button" class="btn-sm sp-del" data-id="${escapeHTML(p.id)}">删除</button>
          </td>
        </tr>`;
      })
      .join("");
    bodyEl.innerHTML = `<section class="panel">
      <div class="rowhead">
        <h2>记忆方案列表</h2>
        <div class="actions">
          <button type="button" id="sp-diff-btn" ${selectedForDiff.size === 2 ? "" : "disabled"}>对比所选 2 份方案（Config Diff）</button>
          <button type="button" class="primary" id="sp-new-btn">+ 新建记忆方案</button>
        </div>
      </div>
      <div class="tablewrap"><table>
        <thead><tr><th class="col-fit">对比</th><th>方案名称</th><th>对象</th><th>核心方法摘要</th><th>版本 / 指纹</th><th>例行</th><th class="col-actions">操作</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="7" class="muted">暂无记忆方案</td></tr>'}</tbody>
      </table></div>
    </section>`;

    bodyEl.querySelectorAll(".sp-diff-chk").forEach((chk) => {
      chk.onchange = () => {
        if (chk.checked) {
          if (selectedForDiff.size >= 2) {
            chk.checked = false;
            notify("最多同时勾选 2 份方案进行对比");
            return;
          }
          selectedForDiff.add(chk.value);
        } else {
          selectedForDiff.delete(chk.value);
        }
        const btn = document.getElementById("sp-diff-btn");
        if (btn) btn.disabled = selectedForDiff.size !== 2;
      };
    });
    document.getElementById("sp-diff-btn").onclick = async () => {
      if (selectedForDiff.size !== 2) return;
      const [a, b] = [...selectedForDiff];
      try {
        const doc = await api(`/api/system-profiles/diff?a=${encodeURIComponent(a)}&b=${encodeURIComponent(b)}`);
        await renderProfileDiffModal(diffSlot, doc, escapeHTML);
      } catch (e) {
        notify(e.message);
      }
    };
    document.getElementById("sp-new-btn").onclick = () => openSystemProfileEditor(null);
    bodyEl.querySelectorAll(".sp-edit").forEach((b) => {
      b.onclick = () => {
        const found = sysProfiles.find((x) => x.id === b.dataset.id);
        if (found) openSystemProfileEditor(found);
      };
    });
    bodyEl.querySelectorAll(".sp-del").forEach((b) => {
      b.onclick = async () => {
        if (!window.confirm(`确认删除记忆方案 ${b.dataset.id}？`)) return;
        try {
          await api(`/api/system-profiles/${encodeURIComponent(b.dataset.id)}/delete`, {});
          notify("已删除记忆方案");
          sysProfiles = (await api("/api/system-profiles")).profiles || [];
          renderSystemTab();
        } catch (e) {
          notify(e.message);
        }
      };
    });
  }

  function openSystemProfileEditor(existing) {
    if (typeof window.renderCanonicalProfileEditor === "function") {
      window.renderCanonicalProfileEditor(editorSlot, {
        existing,
        onSaved: async () => {
          editorSlot.innerHTML = "";
          sysProfiles = (await api("/api/system-profiles")).profiles || [];
          renderSystemTab();
        },
        onCancel: () => { editorSlot.innerHTML = ""; },
      });
      return;
    }
    const isEdit = Boolean(existing);
    const subj = existing?.subject_id || "agent_memory";
    const m = existing?.method || { engine: "in_memory", access_mode: "sdk", infer: true, classifier: "llm", rewrite: false, overrides: {} };
    editorSlot.innerHTML = `<section class="panel">
      <div class="rowhead"><h2>${isEdit ? "编辑记忆方案" : "新建记忆方案"}</h2><button type="button" id="sp-ed-cancel">取消</button></div>
      <form id="sp-ed-form">
        <div class="form-row">
          <label>方案名称<input type="text" id="sp-ed-name" required value="${escapeHTML(existing?.name || "")}" /></label>
          <label>测试对象
            <select id="sp-ed-subj" ${isEdit ? "disabled" : ""}>
              <option value="agent_memory" ${subj === "agent_memory" ? "selected" : ""}>Agent Memory</option>
              <option value="resurface" ${subj === "resurface" ? "selected" : ""}>Resurface</option>
              <option value="mnemotree" ${subj === "mnemotree" ? "selected" : ""}>mnemotree</option>
            </select>
          </label>
          <label>检索深度 Top K<input type="number" id="sp-ed-cutoff" min="1" max="200" value="${existing?.cutoff || 50}" /></label>
        </div>
        <label>说明<input type="text" id="sp-ed-desc" value="${escapeHTML(existing?.description || "")}" /></label>
        <label><input type="checkbox" id="sp-ed-routine" ${existing?.daily_routine ? "checked" : ""} /> 加入每日例行</label>
        <label>方法配置 JSON（仅纯方法字段）<textarea id="sp-ed-method" rows="8" spellcheck="false">${escapeHTML(JSON.stringify(m, null, 2))}</textarea></label>
        <div class="actions"><button type="submit" class="primary">保存方案</button><span id="sp-ed-err" class="error-inline"></span></div>
      </form>
    </section>`;
    document.getElementById("sp-ed-cancel").onclick = () => { editorSlot.innerHTML = ""; };
    document.getElementById("sp-ed-form").onsubmit = async (ev) => {
      ev.preventDefault();
      const errEl = document.getElementById("sp-ed-err");
      errEl.textContent = "";
      try {
        const methodObj = JSON.parse(document.getElementById("sp-ed-method").value);
        const payload = {
          name: document.getElementById("sp-ed-name").value.trim(),
          description: document.getElementById("sp-ed-desc").value.trim(),
          subject_id: document.getElementById("sp-ed-subj").value,
          cutoff: Number(document.getElementById("sp-ed-cutoff").value),
          daily_routine: document.getElementById("sp-ed-routine").checked,
          method: methodObj,
        };
        const url = isEdit ? `/api/system-profiles/${encodeURIComponent(existing.id)}` : "/api/system-profiles";
        await api(url, payload);
        notify("记忆方案已保存");
        editorSlot.innerHTML = "";
        sysProfiles = (await api("/api/system-profiles")).profiles || [];
        renderSystemTab();
      } catch (e) {
        errEl.textContent = e.message;
      }
    };
  }

  function renderModelsTab() {
    const rows = modProfiles
      .map((m) => {
        const r = m.roles || {};
        return `<tr>
          <td><strong>${escapeHTML(m.name)}</strong> ${m.is_default ? '<span class="source-tag routine">默认</span>' : ""}<div class="help">${escapeHTML(m.description || "")}</div></td>
          <td><code>${escapeHTML(r.construction_llm?.model || "")}</code><div class="help">${escapeHTML(r.construction_llm?.base_url || "")}</div></td>
          <td><code>${escapeHTML(r.qa_llm?.model || "")}</code></td>
          <td><code>${escapeHTML(r.judge_llm?.model || "")}</code><div class="help">FP <code>${escapeHTML(shortFp(m.judge_model_fingerprint))}</code></div></td>
          <td><code>${escapeHTML(r.embedding?.model || "")}</code> (${r.embedding?.dimensions || 1024}d)</td>
          <td>${r.reranker?.enabled ? `<code>${escapeHTML(r.reranker.model)}</code>` : '<span class="muted">关闭</span>'}</td>
          <td class="col-actions">
            <button type="button" class="btn-sm mp-edit" data-id="${escapeHTML(m.id)}">编辑</button>
            <button type="button" class="btn-sm mp-del" data-id="${escapeHTML(m.id)}">删除</button>
          </td>
        </tr>`;
      })
      .join("");
    bodyEl.innerHTML = `<section class="panel">
      <div class="rowhead">
        <h2>模型预设（5 角色托管，严禁落盘明文 Key）</h2>
        <button type="button" class="primary" id="mp-new-btn">+ 新建模型预设</button>
      </div>
      <div class="tablewrap"><table>
        <thead><tr><th>预设名称</th><th>写入/抽取 LLM</th><th>问答 LLM</th><th>判分 Judge LLM</th><th>Embedding</th><th>Reranker</th><th class="col-actions">操作</th></tr></thead>
        <tbody>${rows}</tbody>
      </table></div>
    </section>`;
    document.getElementById("mp-new-btn").onclick = () => openModelProfileEditor(null);
    bodyEl.querySelectorAll(".mp-edit").forEach((b) => {
      b.onclick = () => {
        const found = modProfiles.find((x) => x.id === b.dataset.id);
        if (found) openModelProfileEditor(found);
      };
    });
    bodyEl.querySelectorAll(".mp-del").forEach((b) => {
      b.onclick = async () => {
        if (!window.confirm(`确认删除模型预设 ${b.dataset.id}？`)) return;
        try {
          await api(`/api/model-profiles/${encodeURIComponent(b.dataset.id)}/delete`, {});
          notify("已删除模型预设");
          modProfiles = (await api("/api/model-profiles")).profiles || [];
          renderModelsTab();
        } catch (e) {
          notify(e.message);
        }
      };
    });
  }

  function openModelProfileEditor(existing) {
    const isEdit = Boolean(existing);
    const baseRoles = existing?.roles || (modProfiles[0]?.roles) || {
      construction_llm: { model: "DeepSeek-V4.1-Flash-1017", base_url: "http://113.46.219.251/v1", api_key_env: "CONSOLE_DEFAULT_API_KEY", max_tokens: 65536, temperature: 0, rpm: 45 },
      qa_llm: { model: "DeepSeek-V4.1-Flash-1017", base_url: "http://113.46.219.251/v1", api_key_env: "CONSOLE_DEFAULT_API_KEY", max_tokens: 65536, temperature: 0, rpm: 45 },
      judge_llm: { model: "DeepSeek-V4.1-Flash-1017", base_url: "http://113.46.219.251/v1", api_key_env: "CONSOLE_DEFAULT_API_KEY", max_tokens: 65536, temperature: 0, rpm: 45 },
      embedding: { model: "bge-m3:567m", base_url: "http://127.0.0.1:11434/v1", api_key_env: "", dimensions: 1024, max_batch: 64 },
      reranker: { enabled: false, model: "", base_url: "", api_key_env: "", dialect: "cohere" },
    };
    const r = baseRoles;
    editorSlot.innerHTML = `<section class="panel">
      <div class="rowhead"><h2>${isEdit ? "编辑模型预设" : "新建模型预设"}</h2><button type="button" id="mp-ed-cancel">取消</button></div>
      <form id="mp-ed-form">
        <div class="form-row">
          <label>预设名称<input type="text" id="mp-name" required value="${escapeHTML(existing?.name || "")}" /></label>
          <label>说明<input type="text" id="mp-desc" value="${escapeHTML(existing?.description || "")}" /></label>
          <label><input type="checkbox" id="mp-def" ${existing?.is_default ? "checked" : ""} /> 设为默认模型预设</label>
        </div>
        <fieldset><legend>写入 / 抽取 LLM（construction_llm）</legend><div class="form-row">
          <label>Model<input type="text" id="mp-c-model" required value="${escapeHTML(r.construction_llm?.model || "")}" /></label>
          <label>Base URL<input type="text" id="mp-c-url" required value="${escapeHTML(r.construction_llm?.base_url || "")}" /></label>
          <label>Key 环境变量名<input type="text" id="mp-c-env" value="${escapeHTML(r.construction_llm?.api_key_env || "")}" placeholder="如 CONSOLE_DEFAULT_API_KEY" /></label>
          <label>max_tokens<input type="number" id="mp-c-max" value="${r.construction_llm?.max_tokens || 65536}" /></label>
          <label>RPM<input type="number" id="mp-c-rpm" value="${r.construction_llm?.rpm || 45}" /></label>
        </div></fieldset>
        <fieldset><legend>问答 LLM（qa_llm）</legend><div class="form-row">
          <label>Model<input type="text" id="mp-q-model" required value="${escapeHTML(r.qa_llm?.model || "")}" /></label>
          <label>Base URL<input type="text" id="mp-q-url" required value="${escapeHTML(r.qa_llm?.base_url || "")}" /></label>
          <label>Key 环境变量名<input type="text" id="mp-q-env" value="${escapeHTML(r.qa_llm?.api_key_env || "")}" /></label>
        </div></fieldset>
        <fieldset><legend>判分 Judge LLM（judge_llm · 独立指纹追踪）</legend><div class="form-row">
          <label>Model<input type="text" id="mp-j-model" required value="${escapeHTML(r.judge_llm?.model || "")}" /></label>
          <label>Base URL<input type="text" id="mp-j-url" required value="${escapeHTML(r.judge_llm?.base_url || "")}" /></label>
          <label>Key 环境变量名<input type="text" id="mp-j-env" value="${escapeHTML(r.judge_llm?.api_key_env || "")}" /></label>
        </div></fieldset>
        <fieldset><legend>Embedding</legend><div class="form-row">
          <label>Model<input type="text" id="mp-e-model" required value="${escapeHTML(r.embedding?.model || "")}" /></label>
          <label>Base URL<input type="text" id="mp-e-url" required value="${escapeHTML(r.embedding?.base_url || "")}" /></label>
          <label>维度<input type="number" id="mp-e-dim" value="${r.embedding?.dimensions || 1024}" /></label>
          <label>Key 环境变量名<input type="text" id="mp-e-env" value="${escapeHTML(r.embedding?.api_key_env || "")}" /></label>
        </div></fieldset>
        <fieldset><legend>外部 Reranker（可选）</legend><div class="form-row">
          <label><input type="checkbox" id="mp-r-en" ${r.reranker?.enabled ? "checked" : ""} /> 启用外部精排</label>
          <label>Model<input type="text" id="mp-r-model" value="${escapeHTML(r.reranker?.model || "")}" /></label>
          <label>Base URL<input type="text" id="mp-r-url" value="${escapeHTML(r.reranker?.base_url || "")}" /></label>
          <label>协议<select id="mp-r-dialect"><option value="cohere" ${r.reranker?.dialect !== "dashscope" ? "selected" : ""}>cohere</option><option value="dashscope" ${r.reranker?.dialect === "dashscope" ? "selected" : ""}>dashscope</option></select></label>
          <label>Key 环境变量名<input type="text" id="mp-r-env" value="${escapeHTML(r.reranker?.api_key_env || "")}" /></label>
        </div></fieldset>
        <div class="actions"><button type="submit" class="primary">保存模型预设</button><span id="mp-ed-err" class="error-inline"></span></div>
      </form>
    </section>`;
    document.getElementById("mp-ed-cancel").onclick = () => { editorSlot.innerHTML = ""; };
    document.getElementById("mp-ed-form").onsubmit = async (ev) => {
      ev.preventDefault();
      const errEl = document.getElementById("mp-ed-err");
      errEl.textContent = "";
      try {
        const maxTok = Number(document.getElementById("mp-c-max").value) || 65536;
        const rpm = Number(document.getElementById("mp-c-rpm").value) || 45;
        const payload = {
          name: document.getElementById("mp-name").value.trim(),
          description: document.getElementById("mp-desc").value.trim(),
          is_default: document.getElementById("mp-def").checked,
          roles: {
            construction_llm: {
              model: document.getElementById("mp-c-model").value.trim(),
              base_url: document.getElementById("mp-c-url").value.trim(),
              api_key_env: document.getElementById("mp-c-env").value.trim(),
              max_tokens: maxTok,
              temperature: 0.0,
              rpm,
            },
            qa_llm: {
              model: document.getElementById("mp-q-model").value.trim(),
              base_url: document.getElementById("mp-q-url").value.trim(),
              api_key_env: document.getElementById("mp-q-env").value.trim(),
              max_tokens: maxTok,
              temperature: 0.0,
              rpm,
            },
            judge_llm: {
              model: document.getElementById("mp-j-model").value.trim(),
              base_url: document.getElementById("mp-j-url").value.trim(),
              api_key_env: document.getElementById("mp-j-env").value.trim(),
              max_tokens: maxTok,
              temperature: 0.0,
              rpm,
            },
            embedding: {
              model: document.getElementById("mp-e-model").value.trim(),
              base_url: document.getElementById("mp-e-url").value.trim(),
              api_key_env: document.getElementById("mp-e-env").value.trim(),
              dimensions: Number(document.getElementById("mp-e-dim").value) || 1024,
              max_batch: 64,
            },
            reranker: {
              enabled: document.getElementById("mp-r-en").checked,
              model: document.getElementById("mp-r-model").value.trim(),
              base_url: document.getElementById("mp-r-url").value.trim(),
              api_key_env: document.getElementById("mp-r-env").value.trim(),
              dialect: document.getElementById("mp-r-dialect").value,
            },
          },
        };
        const url = isEdit ? `/api/model-profiles/${encodeURIComponent(existing.id)}` : "/api/model-profiles";
        await api(url, payload);
        notify("模型预设已保存");
        editorSlot.innerHTML = "";
        modProfiles = (await api("/api/model-profiles")).profiles || [];
        renderModelsTab();
      } catch (e) {
        errEl.textContent = e.message;
      }
    };
  }

  main.querySelectorAll(".tab-btn[data-ptab]").forEach((btn) => {
    btn.onclick = () => {
      activeTab = btn.dataset.ptab;
      main.querySelectorAll(".tab-btn[data-ptab]").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.ptab === activeTab)));
      diffSlot.innerHTML = "";
      editorSlot.innerHTML = "";
      if (activeTab === "models") renderModelsTab();
      else renderSystemTab();
    };
  });

  if (activeTab === "models") renderModelsTab();
  else renderSystemTab();
}
