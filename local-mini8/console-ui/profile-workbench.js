/* Unified Orthogonal Profile Workbench:
 * - #/launch: 4-dimension Run Launcher (single task / multi-profile suite / 1D safe sweep / targeted query_ids)
 * - #/configs (and #/profiles): Unified Configuration Management (System Profiles / Model Profiles / Legacy Drafts)
 * - #/environments ops panels: Static SUT Schema / daily_prune cleanup / Regression Gate Webhook
 */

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
      const packs = (m.feature_packs || []).join(" · ") || "基础直写";
      const ovCount = Object.keys(m.overrides || {}).length;
      const ovTxt = ovCount ? ` · +${ovCount} 覆写` : "";
      return `${m.engine || "in_memory"} · ${m.base_preset || "baseline"} · [${packs}]${ovTxt} · Top ${prof.cutoff}`;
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
      const kindLabel = c.kind === "added" ? "新增" : c.kind === "removed" ? "移除" : "变更";
      return `<tr class="${cls}">
        <td class="cell-wrap"><code>${escapeHTML(c.path)}</code></td>
        <td class="col-fit"><span class="badge">${kindLabel}</span></td>
        <td class="cell-wrap"><code>${escapeHTML(JSON.stringify(c.base))}</code></td>
        <td class="cell-wrap"><code>${escapeHTML(JSON.stringify(c.head))}</code></td>
      </tr>`;
    })
    .join("");
  container.innerHTML = `<section class="panel profile-diff-panel">
    <div class="rowhead">
      <h2>方案配置差异（Config Diff）</h2>
      <div class="actions"><button type="button" id="close-profile-diff">关闭</button></div>
    </div>
    <p class="help wb-help-top">
      基线：<strong>${escapeHTML(diffDoc.base_label)}</strong> <code>${escapeHTML(shortFp(diffDoc.base_fingerprint))}</code>
      &rarr; 对照：<strong>${escapeHTML(diffDoc.head_label)}</strong> <code>${escapeHTML(shortFp(diffDoc.head_fingerprint))}</code>
      （共 ${diffDoc.change_count} 项差异）
    </p>
    ${diffDoc.same
      ? '<p class="muted wb-help-flush">两份记忆方案的纯方法配置完全一致（仅名称、说明或例行标记不同）。</p>'
      : `<div class="tablewrap"><table><thead><tr><th>配置路径</th><th class="col-fit">变更</th><th>基线值</th><th>对照值</th></tr></thead><tbody>${rows}</tbody></table></div>`}
  </section>`;
  const closeBtn = container.querySelector("#close-profile-diff");
  if (closeBtn) closeBtn.onclick = () => { container.innerHTML = ""; };
}

/* =========================================================================
 * #/launch — 4-Dimension Run Launcher
 * ========================================================================= */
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
  const isTargetedInit = Boolean(initialQueryIds.length || evalSetId);

  let subjFilter = "all";

  const modelOptions = modProfiles
    .map((m) => `<option value="${escapeHTML(m.id)}" ${defaultMp && m.id === defaultMp.id ? "selected" : ""}>${escapeHTML(m.name)} (${escapeHTML(m.roles?.construction_llm?.model || "")})</option>`)
    .join("");

  const sampleOptions = Object.entries(sampleCatalog)
    .map(([key, info]) => `<option value="${escapeHTML(key)}" ${key === presetSample ? "selected" : ""}>${escapeHTML(info.label)}（${info.count} 题）</option>`)
    .join("");

  main.innerHTML =
    header(
      "发起评测",
      "四维正交组合：选 1 个记忆方案启动单任务；多选 2+ 方案或启用 1D 扫参自动以对比套件运行并生成横向汇总与 Diff。",
      `<a class="btn" href="#/configs">管理方案与模型预设</a>`,
      "发起评测",
    ) +
    `<form id="launch-form">
      <div class="launch-layout">
        <div class="launch-col">
          <section class="panel">
            <div class="rowhead">
              <h2 class="wb-step-title"><span class="wb-step-num">1</span>选择记忆方案</h2>
              <div class="kind-pills" id="launch-subj-pills" role="group" aria-label="按对象筛选">
                <button type="button" data-sf="all" aria-pressed="true">全部</button>
                <button type="button" data-sf="agent_memory" aria-pressed="false">Agent Memory</button>
                <button type="button" data-sf="resurface" aria-pressed="false">Resurface</button>
                <button type="button" data-sf="mnemotree" aria-pressed="false">mnemotree</button>
              </div>
            </div>
            <div id="launch-profile-list" class="launch-profile-list"></div>
          </section>

          <section class="panel">
            <div class="rowhead">
              <h2 class="wb-step-title"><span class="wb-step-num">2</span>评测题集（Eval Set）</h2>
              <div class="kind-pills" id="launch-sample-pills" role="group" aria-label="题集模式">
                <button type="button" data-sm="preset" aria-pressed="${!isTargetedInit}">标准预设题集</button>
                <button type="button" data-sm="targeted" aria-pressed="${isTargetedInit}">定向题单（Query IDs）</button>
              </div>
            </div>
            <div id="launch-preset-wrap" ${isTargetedInit ? "hidden" : ""}>
              <div class="form-row">
                <label>预设题集档位
                  <select id="launch-sample-preset">${sampleOptions}</select>
                </label>
              </div>
            </div>
            <div id="launch-targeted-wrap" ${isTargetedInit ? "" : "hidden"}>
              <label>题目 ID 列表（支持逗号、空格或换行分隔；自动隔离于官方趋势）
                <textarea id="launch-query-ids" class="wb-textarea" rows="4" placeholder="粘贴题目 query_id，或从单次报告 / 配对 Diff 页一键带入">${escapeHTML(initialQueryIds.join("\n"))}</textarea>
              </label>
              <div class="wb-action-bar">
                <button type="button" id="launch-preview-targeted">预估题量与对话历史数</button>
                <span id="launch-targeted-summary" class="wb-status-inline" role="status"></span>
              </div>
            </div>
          </section>
        </div>

        <div class="launch-col">
          <section class="panel">
            <div class="rowhead">
              <h2 class="wb-step-title"><span class="wb-step-num">3</span>代码来源（SUT）</h2>
              <span class="wb-muted-sm">仅作用于 Agent Memory</span>
            </div>
            <div class="sut-mode-row">
              <label class="radio-inline"><input type="radio" name="launch_sut_mode" value="official" checked /> <span>官方 mem2.0（<code>${escapeHTML((settings?.revision || "").slice(0, 12) || "默认")}</code>）</span></label>
              <label class="radio-inline"><input type="radio" name="launch_sut_mode" value="custom" /> <span>Fork 分支 / MR 链接</span></label>
            </div>
            <div id="launch-sut-custom" hidden>
              <div class="form-row">
                <label>仓库地址（可选，留空用官方仓）
                  <input type="text" id="launch-sut-repo" placeholder="https://gitcode.com/openJiuwen/agent-memory.git" />
                </label>
                <label>分支 / MR 号或链接
                  <input type="text" id="launch-sut-ref" placeholder="如 feat/xxx 或 !559" />
                </label>
              </div>
              <div class="wb-action-bar">
                <button type="button" id="launch-verify-ref">校验分支 / MR</button>
                <span id="launch-ref-status" class="wb-status-inline" role="status"></span>
              </div>
            </div>
          </section>

          <section class="panel">
            <div class="rowhead">
              <h2 class="wb-step-title"><span class="wb-step-num">4</span>模型预设与运行参数</h2>
            </div>
            <div class="form-row">
              <label>模型预设（Model Profile）
                <select id="launch-model-profile">${modelOptions}</select>
              </label>
              <label>任务名覆写（可选，仅单任务生效）
                <input type="text" id="launch-name" placeholder="留空沿用所选记忆方案名" />
              </label>
            </div>
            <div id="launch-model-summary" class="model-summary-box"></div>

            <details class="runtime-fold">
              <summary>运行与存储参数（shared_ro 只读缓存 · ephemeral-docker · 5 Workers）</summary>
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
                <label>并发 Workers
                  <input type="number" id="launch-workers" value="5" min="1" max="40" />
                </label>
                <label>截止时间（套件可选，HH:MM）
                  <input type="text" id="launch-deadline" placeholder="如 08:00，留空不限时" />
                </label>
              </div>
              <div class="form-row">
                <label>临时主模型 API Key（可选，不落盘）
                  <input type="password" id="launch-api-key" autocomplete="off" placeholder="留空使用模型预设绑定的环境变量" />
                </label>
                <label>临时精排 API Key（可选，不落盘）
                  <input type="password" id="launch-rerank-key" autocomplete="off" />
                </label>
              </div>
            </details>

            <div id="launch-sweep-slot"></div>
          </section>
        </div>
      </div>

      <div class="launch-bar">
        <div class="launch-bar-summary">
          <span class="badge running" id="launch-mode-badge">单任务模式</span>
          <span id="launch-bar-text"></span>
          <span id="launch-error" class="error-inline" role="alert"></span>
        </div>
        <div class="actions">
          <a class="btn" href="#/tasks">取消</a>
          <button type="submit" class="primary" id="launch-submit">立即发起评测</button>
        </div>
      </div>
    </form>`;

  const form = document.getElementById("launch-form");
  const listHost = document.getElementById("launch-profile-list");
  const modeBadge = document.getElementById("launch-mode-badge");
  const barText = document.getElementById("launch-bar-text");
  const submitBtn = document.getElementById("launch-submit");
  const errEl = document.getElementById("launch-error");
  const mpSelect = document.getElementById("launch-model-profile");
  const mpSummary = document.getElementById("launch-model-summary");
  const presetWrap = document.getElementById("launch-preset-wrap");
  const targetedWrap = document.getElementById("launch-targeted-wrap");
  const presetSel = document.getElementById("launch-sample-preset");
  const qidsInput = document.getElementById("launch-query-ids");
  const targetedSummary = document.getElementById("launch-targeted-summary");

  let sampleMode = isTargetedInit ? "targeted" : "preset";
  const selectedIds = new Set(preselectedIds);

  function selectedProfileIds() {
    return sysProfiles.filter((p) => selectedIds.has(p.id)).map((p) => p.id);
  }

  function renderProfileCards() {
    const visible = sysProfiles.filter((p) => subjFilter === "all" || p.subject_id === subjFilter);
    if (!visible.length) {
      listHost.innerHTML = '<p class="wb-empty-note">当前筛选下暂无记忆方案，请前往 <a href="#/configs">配置管理</a> 创建。</p>';
      return;
    }
    listHost.innerHTML = visible
      .map((p) => {
        const checked = selectedIds.has(p.id) ? "checked" : "";
        const routineTag = p.daily_routine ? '<span class="source-tag scheduled">每日例行</span>' : "";
        return `<label class="launch-profile-card">
          <input type="checkbox" name="launch_profile" value="${escapeHTML(p.id)}" ${checked} />
          <div class="launch-profile-body">
            <div class="launch-profile-title">
              <strong>${escapeHTML(p.name)}</strong>
              <span class="badge">${escapeHTML(SUBJECT_LABELS[p.subject_id] || p.subject_id)}</span>
              ${routineTag}
              <code title="纯方法指纹">${escapeHTML(shortFp(p.config_fingerprint))}</code>
              <span class="wb-muted-xs">v${p.revision || 1}</span>
            </div>
            <div class="launch-profile-meta">${escapeHTML(summarizeMethod(p))}</div>
          </div>
        </label>`;
      })
      .join("");
    listHost.querySelectorAll('input[name="launch_profile"]').forEach((el) => {
      el.onchange = () => {
        if (el.checked) selectedIds.add(el.value);
        else selectedIds.delete(el.value);
        updateSummaryBar();
      };
    });
  }

  function updateSummaryBar() {
    const ids = selectedProfileIds();
    const sw = typeof window.collectSweepPayload === "function" ? window.collectSweepPayload() : null;
    const mp = modProfiles.find((m) => m.id === mpSelect.value);
    const sampleTxt = sampleMode === "targeted"
      ? `定向题单（${qidsInput.value.split(/[\s,]+/).filter(Boolean).length} 题）`
      : (sampleCatalog[presetSel.value]?.label || presetSel.value);

    if (sw && ids.length === 1) {
      modeBadge.textContent = `1D 扫参套件（${sw.values.length} 变体）`;
      submitBtn.textContent = `启动 ${sw.values.length} 变体对比套件`;
    } else if (ids.length > 1) {
      modeBadge.textContent = `对比套件（${ids.length} 方案）`;
      submitBtn.textContent = `启动 ${ids.length} 方案对比套件`;
    } else if (ids.length === 1) {
      modeBadge.textContent = "单任务模式";
      submitBtn.textContent = "启动单任务评测";
    } else {
      modeBadge.textContent = "未选方案";
      submitBtn.textContent = "请至少选择 1 个方案";
    }
    submitBtn.disabled = ids.length === 0;
    barText.textContent = `${sampleTxt} · 模型组：${mp?.name || "默认"}`;
  }

  function updateModelSummary() {
    const mp = modProfiles.find((m) => m.id === mpSelect.value);
    if (!mp) { mpSummary.textContent = ""; return; }
    const r = mp.roles || {};
    mpSummary.innerHTML =
      `<div>写入/抽取：<code>${escapeHTML(r.construction_llm?.model || "")}</code> · 问答：<code>${escapeHTML(r.qa_llm?.model || "")}</code> · Judge：<code>${escapeHTML(r.judge_llm?.model || "")}</code></div>` +
      `<div>Embedding：<code>${escapeHTML(r.embedding?.model || "")}</code> (${r.embedding?.dimensions || 1024}d)` +
      (r.reranker?.enabled ? ` · 精排：<code>${escapeHTML(r.reranker.model)}</code>` : " · 精排：关闭") +
      ` · 指纹 <code>SUT:${escapeHTML(shortFp(mp.sut_model_fingerprint))}</code> / <code>Judge:${escapeHTML(shortFp(mp.judge_model_fingerprint))}</code></div>`;
    updateSummaryBar();
  }

  document.getElementById("launch-subj-pills").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-sf]");
    if (!btn) return;
    subjFilter = btn.dataset.sf;
    document.querySelectorAll("#launch-subj-pills button").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
    renderProfileCards();
  });

  document.getElementById("launch-sample-pills").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-sm]");
    if (!btn) return;
    sampleMode = btn.dataset.sm;
    document.querySelectorAll("#launch-sample-pills button").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
    presetWrap.hidden = sampleMode !== "preset";
    targetedWrap.hidden = sampleMode !== "targeted";
    updateSummaryBar();
  });

  form.querySelectorAll('input[name="launch_sut_mode"]').forEach((el) => {
    el.onchange = () => {
      document.getElementById("launch-sut-custom").hidden = el.value !== "custom" || !el.checked;
    };
  });
  presetSel.onchange = updateSummaryBar;
  qidsInput.oninput = updateSummaryBar;
  mpSelect.onchange = updateModelSummary;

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
      if (gen !== generation || !targetedSummary.isConnected) return;
      const missingTxt = res.missing_ids?.length ? `（未找到 ${res.missing_ids.length} 题）` : "";
      targetedSummary.textContent = `命中 ${res.query_count} 题 / 涉及 ${res.history_count} 段对话历史${missingTxt}`;
    } catch (e) {
      if (gen === generation && targetedSummary.isConnected) {
        targetedSummary.textContent = `预估失败：${e.message}`;
      }
    }
  }
  document.getElementById("launch-preview-targeted").onclick = previewTargeted;

  if (evalSetId) {
    try {
      const es = await api(`/api/eval-sets/${encodeURIComponent(evalSetId)}`);
      if (gen !== generation || !qidsInput.isConnected) return;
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
      onChange: updateSummaryBar,
    });
  }

  renderProfileCards();
  updateModelSummary();

  form.onsubmit = async (ev) => {
    ev.preventDefault();
    errEl.textContent = "";
    const pids = selectedProfileIds();
    if (!pids.length) {
      errEl.textContent = "请至少勾选一个记忆方案。";
      return;
    }
    let sampleSpec = presetSel.value;
    if (sampleMode === "targeted") {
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
    if (pids.length === 1 && typeof window.collectSweepPayload === "function") {
      const swEnabled = document.getElementById("sw-enable")?.checked;
      const sw = window.collectSweepPayload();
      if (swEnabled && !sw) {
        errEl.textContent = "已启用 1D 参数扫描，请填写至少 2 个逗号分隔的取值（或取消勾选 1D 参数扫描）。";
        return;
      }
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

/* =========================================================================
 * #/configs (and #/profiles) — Unified Configuration Management
 * ========================================================================= */
async function profilesPage(gen, query) {
  const [spRes, mpRes] = await Promise.all([
    api("/api/system-profiles"),
    api("/api/model-profiles"),
  ]);
  if (gen !== generation) return;
  let sysProfiles = spRes.profiles || [];
  let modProfiles = mpRes.profiles || [];
  const params = new URLSearchParams(query || "");
  let activeTab = ["models", "legacy"].includes(params.get("tab")) ? params.get("tab") : "system";
  let subjFilter = "all";
  const selectedForDiff = new Set();

  main.innerHTML =
    header(
      "配置管理",
      "统一管理纯方法记忆方案（同步驱动每日定时与手动评测）与 5 角色模型预设，支持版本指纹追踪与方案 Config Diff。",
    ) +
    `<div class="subject-tabs" id="cfg-main-tabs" role="tablist" aria-label="配置管理分类">
      <button type="button" role="tab" data-ptab="system" aria-selected="${activeTab === "system"}">记忆方案（${sysProfiles.length}）</button>
      <button type="button" role="tab" data-ptab="models" aria-selected="${activeTab === "models"}">模型预设（${modProfiles.length}）</button>
      <button type="button" role="tab" data-ptab="legacy" aria-selected="${activeTab === "legacy"}">历史草稿</button>
    </div>
    <div id="profiles-diff-slot"></div>
    <div id="profiles-editor-slot"></div>
    <div id="profiles-body"></div>`;

  const bodyEl = document.getElementById("profiles-body");
  const diffSlot = document.getElementById("profiles-diff-slot");
  const editorSlot = document.getElementById("profiles-editor-slot");

  function refreshTabCounts() {
    const sysBtn = document.querySelector('#cfg-main-tabs button[data-ptab="system"]');
    const modBtn = document.querySelector('#cfg-main-tabs button[data-ptab="models"]');
    if (sysBtn) sysBtn.textContent = `记忆方案（${sysProfiles.length}）`;
    if (modBtn) modBtn.textContent = `模型预设（${modProfiles.length}）`;
  }

  function renderSystemTab() {
    const filtered = sysProfiles.filter((p) => subjFilter === "all" || p.subject_id === subjFilter);
    const rows = filtered
      .map((p) => {
        const checked = selectedForDiff.has(p.id) ? "checked" : "";
        return `<tr>
          <td class="col-chk"><label class="compare-choice"><input type="checkbox" class="sp-diff-chk" value="${escapeHTML(p.id)}" aria-label="选择对比 ${escapeHTML(p.name)}" ${checked} /></label></td>
          <td><strong>${escapeHTML(p.name)}</strong>${p.daily_routine ? '<span class="source-tag scheduled">每日例行</span>' : ""}${p.description ? `<small>${escapeHTML(p.description)}</small>` : ""}</td>
          <td class="col-fit"><span class="badge">${escapeHTML(SUBJECT_LABELS[p.subject_id] || p.subject_id)}</span></td>
          <td class="cell-wrap">${escapeHTML(summarizeMethod(p))}</td>
          <td class="col-fit"><code>v${p.revision || 1}</code> · <code title="${escapeHTML(p.config_fingerprint)}">${escapeHTML(shortFp(p.config_fingerprint))}</code></td>
          <td class="col-fit col-actions">
            <div class="task-links">
              <a href="#/launch?profiles=${encodeURIComponent(p.id)}">发起</a>
              <button type="button" class="link-btn sp-edit" data-id="${escapeHTML(p.id)}">编辑</button>
              <button type="button" class="link-btn sp-copy" data-id="${escapeHTML(p.id)}">复制</button>
              <button type="button" class="link-btn danger-link sp-del" data-id="${escapeHTML(p.id)}">删除</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");
    bodyEl.innerHTML = `<section class="panel">
      <div class="tasks-panel-head">
        <div class="kind-pills" id="cfg-subj-pills" role="group" aria-label="按对象筛选">
          <button type="button" data-sf="all" aria-pressed="${subjFilter === "all"}">全部对象</button>
          <button type="button" data-sf="agent_memory" aria-pressed="${subjFilter === "agent_memory"}">Agent Memory</button>
          <button type="button" data-sf="resurface" aria-pressed="${subjFilter === "resurface"}">Resurface</button>
          <button type="button" data-sf="mnemotree" aria-pressed="${subjFilter === "mnemotree"}">mnemotree</button>
        </div>
        <div class="actions">
          <button type="button" id="sp-diff-btn" ${selectedForDiff.size === 2 ? "" : "disabled"}>对比所选 2 份方案（Config Diff）</button>
          <select id="sp-new-subj" aria-label="新建方案对象">
            <option value="agent_memory">Agent Memory</option>
            <option value="resurface">Resurface</option>
            <option value="mnemotree">mnemotree</option>
          </select>
          <button type="button" class="primary" id="sp-new-btn">+ 新建记忆方案</button>
        </div>
      </div>
      <div class="tablewrap"><table>
        <thead><tr><th class="col-chk">对比</th><th>方案名称</th><th class="col-fit">对象</th><th>核心方法摘要</th><th class="col-fit">版本 / 指纹</th><th class="col-fit col-actions">操作</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="6" class="wb-empty-cell">当前筛选下暂无记忆方案</td></tr>'}</tbody>
      </table></div>
    </section>`;

    const subjPillsEl = bodyEl.querySelector("#cfg-subj-pills");
    if (subjPillsEl) {
      subjPillsEl.addEventListener("click", (ev) => {
        const btn = ev.target.closest("button[data-sf]");
        if (!btn) return;
        subjFilter = btn.dataset.sf;
        renderSystemTab();
      });
    }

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
    document.getElementById("sp-new-btn").onclick = () => {
      const subjSel = document.getElementById("sp-new-subj");
      const chosenSubj = subjSel?.value || "agent_memory";
      openSystemProfileEditor(chosenSubj === "agent_memory" ? null : { subject_id: chosenSubj }, false);
    };
    bodyEl.querySelectorAll(".sp-edit").forEach((b) => {
      b.onclick = () => {
        const found = sysProfiles.find((x) => x.id === b.dataset.id);
        if (found) openSystemProfileEditor(found, false);
      };
    });
    bodyEl.querySelectorAll(".sp-copy").forEach((b) => {
      b.onclick = () => {
        const found = sysProfiles.find((x) => x.id === b.dataset.id);
        if (found) openSystemProfileEditor(found, true);
      };
    });
    bodyEl.querySelectorAll(".sp-del").forEach((b) => {
      b.onclick = async () => {
        const found = sysProfiles.find((x) => x.id === b.dataset.id);
        const label = found?.name || b.dataset.id;
        if (!window.confirm(`确认删除记忆方案「${label}」？`)) return;
        b.disabled = true;
        try {
          await api(`/api/system-profiles/${encodeURIComponent(b.dataset.id)}/delete`, {});
          if (gen !== generation) return;
          selectedForDiff.delete(b.dataset.id);
          notify("已删除记忆方案");
          sysProfiles = (await api("/api/system-profiles")).profiles || [];
          if (gen !== generation) return;
          refreshTabCounts();
          renderSystemTab();
        } catch (e) {
          b.disabled = false;
          notify(e.message);
        }
      };
    });
  }

  let editorOpenSeq = 0;
  function openSystemProfileEditor(existing, asCopy = false) {
    const seq = ++editorOpenSeq;
    const isRealEdit = Boolean(existing?.id) && !asCopy;
    const seed = asCopy && existing
      ? { ...existing, id: "", name: `${existing.name}（副本）`, daily_routine: false, routine_config_group: "", routine_target_id: "", routine_order: null }
      : existing;
    window.renderCanonicalProfileEditor(editorSlot, {
      existing: seed,
      isEdit: isRealEdit,
      isCurrent: () => gen === generation && seq === editorOpenSeq && editorSlot.isConnected,
      onSaved: async () => {
        if (gen !== generation || seq !== editorOpenSeq) return;
        activeFormDirtyCheck = null;
        editorSlot.innerHTML = "";
        sysProfiles = (await api("/api/system-profiles")).profiles || [];
        if (gen !== generation) return;
        refreshTabCounts();
        renderSystemTab();
      },
      onCancel: () => {
        activeFormDirtyCheck = null;
        editorSlot.innerHTML = "";
      },
    });
    editorSlot.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function renderModelsTab() {
    const rows = modProfiles
      .map((m) => {
        const r = m.roles || {};
        return `<tr>
          <td><strong>${escapeHTML(m.name)}</strong>${m.is_default ? '<span class="source-tag scheduled">默认</span>' : ""}${m.description ? `<small>${escapeHTML(m.description)}</small>` : ""}</td>
          <td><code>${escapeHTML(r.construction_llm?.model || "")}</code><small>${escapeHTML(r.construction_llm?.base_url || "")}</small></td>
          <td class="col-fit"><code>${escapeHTML(r.qa_llm?.model || "")}</code></td>
          <td class="col-fit"><code>${escapeHTML(r.judge_llm?.model || "")}</code><small>FP ${escapeHTML(shortFp(m.judge_model_fingerprint))}</small></td>
          <td class="col-fit"><code>${escapeHTML(r.embedding?.model || "")}</code><small>${r.embedding?.dimensions || 1024}d</small></td>
          <td class="col-fit">${r.reranker?.enabled ? `<code>${escapeHTML(r.reranker.model)}</code>` : '<span class="muted">关闭</span>'}</td>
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
      <div class="tablewrap"><table>
        <thead><tr><th>预设名称</th><th>写入 / 抽取 LLM</th><th class="col-fit">问答 LLM</th><th class="col-fit">判分 Judge LLM</th><th class="col-fit">Embedding</th><th class="col-fit">Reranker</th><th class="col-fit col-actions">操作</th></tr></thead>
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
        const found = modProfiles.find((x) => x.id === b.dataset.id);
        const label = found?.name || b.dataset.id;
        if (!window.confirm(`确认删除模型预设「${label}」？`)) return;
        b.disabled = true;
        try {
          await api(`/api/model-profiles/${encodeURIComponent(b.dataset.id)}/delete`, {});
          if (gen !== generation) return;
          notify("已删除模型预设");
          modProfiles = (await api("/api/model-profiles")).profiles || [];
          if (gen !== generation) return;
          refreshTabCounts();
          renderModelsTab();
        } catch (e) {
          b.disabled = false;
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
    let mpDirty = false;
    activeFormDirtyCheck = () => mpDirty;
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
        <fieldset class="wb-fieldset wb-mt-12"><legend>写入 / 抽取 LLM（construction_llm）</legend>
          <div class="mp-role-grid-3">
            <label>Model<input type="text" id="mp-c-model" required value="${escapeHTML(r.construction_llm?.model || "")}" /></label>
            <label>Base URL<input type="text" id="mp-c-url" required value="${escapeHTML(r.construction_llm?.base_url || "")}" /></label>
            <label>Key 环境变量名<input type="text" id="mp-c-env" value="${escapeHTML(r.construction_llm?.api_key_env || "")}" placeholder="CONSOLE_DEFAULT_API_KEY" /></label>
          </div>
          <div class="mp-role-grid-3">
            <label>max_tokens<input type="number" id="mp-c-max" value="${r.construction_llm?.max_tokens ?? 65536}" /></label>
            <label>RPM（限流）<input type="number" id="mp-c-rpm" value="${r.construction_llm?.rpm ?? 45}" /></label>
            <label>Temperature<input type="number" id="mp-c-temp" step="0.05" min="0" max="2" value="${r.construction_llm?.temperature ?? 0}" /></label>
          </div>
        </fieldset>
        <fieldset class="wb-fieldset"><legend>问答 LLM（qa_llm）</legend>
          <div class="mp-role-grid-3">
            <label>Model<input type="text" id="mp-q-model" required value="${escapeHTML(r.qa_llm?.model || "")}" /></label>
            <label>Base URL<input type="text" id="mp-q-url" required value="${escapeHTML(r.qa_llm?.base_url || "")}" /></label>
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
            <label>Base URL<input type="text" id="mp-j-url" required value="${escapeHTML(r.judge_llm?.base_url || "")}" /></label>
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
            <label>Base URL<input type="text" id="mp-e-url" required value="${escapeHTML(r.embedding?.base_url || "")}" /></label>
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
    const closeMpEditor = () => { activeFormDirtyCheck = null; editorSlot.innerHTML = ""; };
    document.getElementById("mp-ed-cancel").onclick = closeMpEditor;
    document.getElementById("mp-ed-cancel-foot").onclick = closeMpEditor;
    document.getElementById("mp-sync-main").onclick = () => {
      mpDirty = true;
      const m = document.getElementById("mp-c-model").value;
      const u = document.getElementById("mp-c-url").value;
      const e = document.getElementById("mp-c-env").value;
      const mt = document.getElementById("mp-c-max").value;
      const rp = document.getElementById("mp-c-rpm").value;
      const tp = document.getElementById("mp-c-temp").value;
      document.getElementById("mp-q-model").value = m;
      document.getElementById("mp-q-url").value = u;
      document.getElementById("mp-q-env").value = e;
      document.getElementById("mp-q-max").value = mt;
      document.getElementById("mp-q-rpm").value = rp;
      document.getElementById("mp-q-temp").value = tp;
      document.getElementById("mp-j-model").value = m;
      document.getElementById("mp-j-url").value = u;
      document.getElementById("mp-j-env").value = e;
      document.getElementById("mp-j-max").value = mt;
      document.getElementById("mp-j-rpm").value = rp;
      document.getElementById("mp-j-temp").value = tp;
      notify("已同步主模型配置到问答与 Judge");
    };
    mpForm.onsubmit = async (ev) => {
      ev.preventDefault();
      const errEl = document.getElementById("mp-ed-err");
      const subBtn = document.getElementById("mp-ed-submit");
      errEl.textContent = "";
      if (subBtn) subBtn.disabled = true;
      try {
        const mergeRole = (prev, patch) => ({ ...(prev && typeof prev === "object" ? prev : {}), ...patch });
        const rolesOut = {
          construction_llm: mergeRole(r.construction_llm, {
            model: document.getElementById("mp-c-model").value.trim(),
            base_url: document.getElementById("mp-c-url").value.trim(),
            api_key_env: document.getElementById("mp-c-env").value.trim(),
            max_tokens: Number(document.getElementById("mp-c-max").value) || 65536,
            temperature: Number(document.getElementById("mp-c-temp").value || 0),
            rpm: Number(document.getElementById("mp-c-rpm").value) || 45,
          }),
          qa_llm: mergeRole(r.qa_llm, {
            model: document.getElementById("mp-q-model").value.trim(),
            base_url: document.getElementById("mp-q-url").value.trim(),
            api_key_env: document.getElementById("mp-q-env").value.trim(),
            max_tokens: Number(document.getElementById("mp-q-max").value) || 65536,
            temperature: Number(document.getElementById("mp-q-temp").value || 0),
            rpm: Number(document.getElementById("mp-q-rpm").value) || 45,
          }),
          judge_llm: mergeRole(r.judge_llm, {
            model: document.getElementById("mp-j-model").value.trim(),
            base_url: document.getElementById("mp-j-url").value.trim(),
            api_key_env: document.getElementById("mp-j-env").value.trim(),
            max_tokens: Number(document.getElementById("mp-j-max").value) || 65536,
            temperature: Number(document.getElementById("mp-j-temp").value || 0),
            rpm: Number(document.getElementById("mp-j-rpm").value) || 45,
          }),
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
        if (r.rewrite_llm && typeof r.rewrite_llm === "object") {
          rolesOut.rewrite_llm = structuredClone(r.rewrite_llm);
        }
        const payload = {
          name: document.getElementById("mp-name").value.trim(),
          description: document.getElementById("mp-desc").value.trim(),
          is_default: document.getElementById("mp-def").checked,
          roles: rolesOut,
        };
        const url = isEdit ? `/api/model-profiles/${encodeURIComponent(existing.id)}` : "/api/model-profiles";
        await api(url, payload);
        if (gen !== generation) return;
        activeFormDirtyCheck = null;
        notify("模型预设已保存");
        editorSlot.innerHTML = "";
        modProfiles = (await api("/api/model-profiles")).profiles || [];
        if (gen !== generation) return;
        refreshTabCounts();
        renderModelsTab();
      } catch (e) {
        errEl.textContent = e.message;
      } finally {
        if (subBtn) subBtn.disabled = false;
      }
    };
    editorSlot.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  async function renderLegacyTab() {
    bodyEl.innerHTML = '<section class="panel"><p class="muted">正在加载历史草稿…</p></section>';
    try {
      const allTasks = await api("/api/tasks");
      if (gen !== generation || activeTab !== "legacy" || !bodyEl.isConnected) return;
      const drafts = (allTasks || []).filter((t) => t.status === "draft" && !t.daily_routine);
      const rows = drafts
        .map((t) => `<tr>
          <td><strong>${escapeHTML(t.config?.name || t.id.slice(0, 8))}</strong><small>${escapeHTML(t.id.slice(0, 12))}</small></td>
          <td class="col-fit"><span class="badge">${escapeHTML(SUBJECT_LABELS[t.config?.subject_id || "agent_memory"] || t.config?.subject_id)}</span></td>
          <td class="col-fit"><code>${escapeHTML(t.config?.model || "")}</code></td>
          <td class="col-fit">${t.planned || 0} 题</td>
          <td class="col-fit col-actions">
            <div class="task-links">
              <a href="#/config/${encodeURIComponent(t.id)}?from=configs">编辑</a>
              <a href="#/copy/${encodeURIComponent(t.id)}">复制</a>
            </div>
          </td>
        </tr>`)
        .join("");
      bodyEl.innerHTML = `<section class="panel">
        <div class="rowhead">
          <h2>历史单任务草稿（旧表单兼容）</h2>
          <a class="btn" href="#/config?from=configs">+ 打开传统单任务表单</a>
        </div>
        <p class="help wb-help-top">推荐优先使用「记忆方案 + 模型预设」并在「发起评测」一屏组合运行；此处仅保留历史草稿与旧版单任务表单入口。</p>
        <div class="tablewrap"><table>
          <thead><tr><th>草稿名称</th><th class="col-fit">对象</th><th class="col-fit">模型</th><th class="col-fit">题量</th><th class="col-fit col-actions">操作</th></tr></thead>
          <tbody>${rows || '<tr><td colspan="5" class="wb-empty-cell">暂无历史草稿</td></tr>'}</tbody>
        </table></div>
      </section>`;
    } catch (e) {
      if (gen === generation && activeTab === "legacy" && bodyEl.isConnected) {
        bodyEl.innerHTML = `<section class="panel"><p class="error-inline">${escapeHTML(e.message)}</p></section>`;
      }
    }
  }

  document.getElementById("cfg-main-tabs").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-ptab]");
    if (!btn) return;
    activeFormDirtyCheck = null;
    editorOpenSeq += 1;
    activeTab = btn.dataset.ptab;
    document.querySelectorAll("#cfg-main-tabs button").forEach((b) => b.setAttribute("aria-selected", String(b === btn)));
    diffSlot.innerHTML = "";
    editorSlot.innerHTML = "";
    if (activeTab === "models") renderModelsTab();
    else if (activeTab === "legacy") renderLegacyTab();
    else renderSystemTab();
  });

  if (activeTab === "models") renderModelsTab();
  else if (activeTab === "legacy") await renderLegacyTab();
  else {
    renderSystemTab();
    const wantedProfileId = params.get("profile") || "";
    if (wantedProfileId) {
      const targetProf = sysProfiles.find((x) => x.id === wantedProfileId || x.routine_target_id === wantedProfileId);
      if (targetProf) openSystemProfileEditor(targetProf, false);
    }
  }
}

/* =========================================================================
 * Phase 65: 3-Level Progressive Canonical Agent Memory Profile Editor
 * ========================================================================= */
window.renderCanonicalProfileEditor = async function renderCanonicalProfileEditor(container, { existing, isEdit = Boolean(existing?.id), isCurrent = () => container.isConnected, onSaved, onCancel }) {
  const initialSubject = existing?.subject_id || "agent_memory";
  const preserveRoutineMeta = (payload, cutoffVal) => {
    if (isEdit && existing) {
      if (Array.isArray(existing.cutoffs) && existing.cutoffs.length > 1) {
        payload.cutoffs = [...new Set([...existing.cutoffs, cutoffVal])].sort((a, b) => a - b);
      }
      if (payload.daily_routine) {
        if (existing.routine_config_group) payload.routine_config_group = existing.routine_config_group;
        if (existing.routine_target_id) payload.routine_target_id = existing.routine_target_id;
        if (existing.routine_order != null) payload.routine_order = existing.routine_order;
      }
    }
    return payload;
  };
  let editorDirty = false;
  activeFormDirtyCheck = () => editorDirty;
  if (initialSubject !== "agent_memory") {
    const sp = existing?.method?.system_params || (initialSubject === "resurface"
      ? { batch_size: 32, embed_max_concurrency: 64, rerank_enabled: false, stem_english: false, neighbour_candidates: true }
      : { batch_size: 32, chunk_size: 1200, chunk_overlap: 200 });
    container.innerHTML = `<section class="panel">
      <div class="rowhead">
        <h2>${isEdit ? "编辑竞品方案" : "新建竞品方案"}（${escapeHTML(SUBJECT_LABELS[initialSubject] || initialSubject)}）</h2>
        <button type="button" id="cp-cancel">取消</button>
      </div>
      <form id="cp-comp-form">
        <div class="form-row-comp">
          <label>方案名称<input type="text" id="cp-name" required value="${escapeHTML(existing?.name || "")}" /></label>
          <label>检索深度 Top K<input type="number" id="cp-cutoff" min="1" max="200" value="${existing?.cutoff || 50}" /></label>
          <label class="switch-inline wb-check-slot"><span class="memory-switch"><input type="checkbox" role="switch" id="cp-routine" ${existing?.daily_routine ? "checked" : ""} /><span aria-hidden="true"></span></span>加入每日例行</label>
        </div>
        <div class="form-row">
          <label>说明<input type="text" id="cp-desc" value="${escapeHTML(existing?.description || "")}" /></label>
        </div>
        <label>原生参数 JSON
          <textarea id="cp-sp-json" class="wb-textarea" rows="6" spellcheck="false">${escapeHTML(JSON.stringify(sp, null, 2))}</textarea>
        </label>
        <div class="wb-form-footer">
          <button type="submit" class="primary" id="cp-comp-submit">保存方案</button>
          <button type="button" id="cp-cancel-foot">取消</button>
          <span id="cp-err" class="error-inline" role="alert"></span>
        </div>
      </form>
    </section>`;
    const compForm = container.querySelector("#cp-comp-form");
    compForm.addEventListener("input", () => { editorDirty = true; });
    compForm.addEventListener("change", () => { editorDirty = true; });
    container.querySelector("#cp-cancel").onclick = onCancel;
    container.querySelector("#cp-cancel-foot").onclick = onCancel;
    compForm.onsubmit = async (ev) => {
      ev.preventDefault();
      const errEl = container.querySelector("#cp-err");
      const subBtn = container.querySelector("#cp-comp-submit");
      errEl.textContent = "";
      if (subBtn) subBtn.disabled = true;
      try {
        const parsed = JSON.parse(container.querySelector("#cp-sp-json").value);
        const cutoffVal = Number(container.querySelector("#cp-cutoff").value);
        const payload = preserveRoutineMeta({
          name: container.querySelector("#cp-name").value.trim(),
          description: container.querySelector("#cp-desc").value.trim(),
          subject_id: initialSubject,
          cutoff: cutoffVal,
          daily_routine: container.querySelector("#cp-routine").checked,
          method: { system_params: parsed },
        }, cutoffVal);
        const url = isEdit ? `/api/system-profiles/${encodeURIComponent(existing.id)}` : "/api/system-profiles";
        await api(url, payload);
        if (!isCurrent()) return;
        editorDirty = false;
        notify("记忆方案已保存");
        await onSaved();
      } catch (e) {
        errEl.textContent = e.message;
      } finally {
        if (subBtn) subBtn.disabled = false;
      }
    };
    return;
  }

  const cat = await api("/api/canonical-profile/catalog");
  if (!isCurrent()) return;
  const curMethod = existing?.method && (existing.method.base_preset || existing.method.feature_packs)
    ? existing.method
    : {
        engine: existing?.method?.engine || cat.default_engine || "in_memory",
        access_mode: existing?.method?.access_mode || "sdk",
        base_preset: "baseline_top50",
        feature_packs: ["write_infer", "hybrid_recall"],
        overrides: {},
      };
  let state = {
    engine: curMethod.engine || "in_memory",
    access_mode: curMethod.access_mode || "sdk",
    base_preset: curMethod.base_preset || "baseline_top50",
    feature_packs: [...(curMethod.feature_packs || ["write_infer", "hybrid_recall"])],
    overrides: { ...(curMethod.overrides || {}) },
  };
  let currentCutoff = Number(existing?.cutoff || 50);
  const existingCutoffs = Array.isArray(existing?.cutoffs) && existing.cutoffs.length > 1 ? existing.cutoffs : undefined;
  let resolvedCache = await api("/api/canonical-profile/resolve", { ...state, cutoff: currentCutoff, ...(existingCutoffs ? { cutoffs: existingCutoffs } : {}) });
  if (!isCurrent()) return;
  let activeLevel = "packs";
  let yamlMode = "diff";
  let canvasHandle = null;
  let canvasDirty = false;
  let yamlDirty = false;

  const presetOpts = (cat.base_presets || [])
    .map((p) => `<option value="${escapeHTML(p.id)}" ${p.id === state.base_preset ? "selected" : ""}>${escapeHTML(p.label)}</option>`)
    .join("");
  const engineOpts = Object.entries(cat.engines || { in_memory: { label: "InMemoryEngine" } })
    .map(([k, v]) => `<option value="${escapeHTML(k)}" ${k === state.engine ? "selected" : ""}>${escapeHTML(v.label || k)}</option>`)
    .join("");

  container.innerHTML = `<section class="panel">
    <div class="rowhead">
      <h2>${isEdit ? "编辑 Agent Memory 方案（单一纯方法真源）" : "新建 Agent Memory 方案（单一纯方法真源）"}</h2>
      <div class="actions">
        <code id="cp-live-fp" title="方案配置指纹">${escapeHTML(shortFp(resolvedCache.system_config_fingerprint || resolvedCache.config_fingerprint))}</code>
        <button type="button" id="cp-cancel">取消</button>
      </div>
    </div>
    <form id="cp-form">
      <div class="form-row-meta">
        <label>方案名称<input type="text" id="cp-name" required value="${escapeHTML(existing?.name || "")}" placeholder="如 baseline + 时序检索" /></label>
        <label>检索深度 Top K<input type="number" id="cp-cutoff" min="1" max="200" value="${existing?.cutoff || 50}" /></label>
        <label>记忆引擎<select id="cp-engine">${engineOpts}</select></label>
        <label>接入方式<select id="cp-access"><option value="sdk" ${state.access_mode !== "mcp" ? "selected" : ""}>SDK 进程内</option><option value="mcp" ${state.access_mode === "mcp" ? "selected" : ""}>MCP 独立服务</option></select></label>
      </div>
      <div class="form-row-desc">
        <label>基线模板（Base Preset）<select id="cp-preset">${presetOpts}</select></label>
        <label>说明<input type="text" id="cp-desc" value="${escapeHTML(existing?.description || "")}" placeholder="说明本次方案关注点" /></label>
        <label class="switch-inline wb-check-slot"><span class="memory-switch"><input type="checkbox" role="switch" id="cp-routine" ${existing?.daily_routine ? "checked" : ""} /><span aria-hidden="true"></span></span>加入每日例行</label>
      </div>
      <div class="wb-level-bar">
        <div class="kind-pills" id="cp-level-pills" role="tablist">
          <button type="button" data-clevel="packs" aria-pressed="true">Level 1 · 能力开关与高频参数</button>
          <button type="button" data-clevel="canvas" aria-pressed="false">Level 2 · 插件流程画布</button>
          <button type="button" data-clevel="yaml" aria-pressed="false">Level 3 · YAML / 相对基线 Diff</button>
        </div>
        <span class="wb-level-hint">三个视图实时同步同一份纯方法配置</span>
      </div>
      <div id="cp-view-packs"></div>
      <div id="cp-view-canvas" hidden></div>
      <div id="cp-view-yaml" hidden></div>
      <div class="wb-form-footer">
        <button type="submit" class="primary">保存记忆方案</button>
        <button type="button" id="cp-cancel-foot">取消</button>
        <span id="cp-err" class="error-inline" role="alert"></span>
      </div>
    </form>
  </section>`;

  const errEl = container.querySelector("#cp-err");
  const fpEl = container.querySelector("#cp-live-fp");
  const packsView = container.querySelector("#cp-view-packs");
  const canvasView = container.querySelector("#cp-view-canvas");
  const yamlView = container.querySelector("#cp-view-yaml");

  function getFlatVal(obj, dotted) {
    return dotted.split(".").reduce((acc, part) => (acc && typeof acc === "object" ? acc[part] : undefined), obj);
  }

  function updateLiveFp(res) {
    fpEl.textContent = shortFp(res.system_config_fingerprint || res.config_fingerprint);
  }

  async function syncResolved(nextState) {
    errEl.textContent = "";
    const cutoffEl = container.querySelector("#cp-cutoff");
    currentCutoff = Number(cutoffEl?.value || currentCutoff || 50);
    const res = await api("/api/canonical-profile/resolve", {
      ...nextState,
      cutoff: currentCutoff,
      ...(existingCutoffs ? { cutoffs: existingCutoffs } : {}),
    });
    if (!isCurrent()) return;
    state = res.canonical;
    resolvedCache = res;
    canvasDirty = false;
    yamlDirty = false;
    editorDirty = true;
    updateLiveFp(res);
    renderActiveLevel();
  }

  async function flushActiveLevelEdits() {
    const cutoffEl = container.querySelector("#cp-cutoff");
    currentCutoff = Number(cutoffEl?.value || currentCutoff || 50);
    if (activeLevel === "canvas" && canvasDirty && canvasHandle) {
      const collected = canvasHandle.collect();
      const nextEngine = collected.engine || state.engine;
      const res = await api("/api/canonical-profile/from-sdk", {
        sdk_profile: collected.profile,
        base_preset: state.base_preset,
        engine: nextEngine,
        access_mode: state.access_mode,
        current_method: state,
        cutoff: currentCutoff,
        ...(existingCutoffs ? { cutoffs: existingCutoffs } : {}),
      });
      if (!isCurrent()) return false;
      state = res.canonical;
      resolvedCache = res;
      const engSel = container.querySelector("#cp-engine");
      if (engSel && state.engine) engSel.value = state.engine;
      canvasDirty = false;
      updateLiveFp(res);
    } else if (activeLevel === "yaml" && yamlMode === "full" && yamlDirty) {
      const ta = yamlView.querySelector("#cp-yaml-text");
      if (ta) {
        const res = await api("/api/canonical-profile/from-yaml", {
          yaml: ta.value,
          base_preset: state.base_preset,
          engine: state.engine,
          access_mode: state.access_mode,
          cutoff: currentCutoff,
          ...(existingCutoffs ? { cutoffs: existingCutoffs } : {}),
        });
        if (!isCurrent()) return false;
        state = res.canonical;
        resolvedCache = res;
        yamlDirty = false;
        updateLiveFp(res);
      }
    }
    return true;
  }

  function renderPacksView() {
    const activeSet = new Set(state.feature_packs);
    const packCards = (cat.feature_packs || [])
      .map((pk) => {
        const checked = activeSet.has(pk.id) ? "checked" : "";
        return `<label class="feature-pack-card">
          <input type="checkbox" class="cp-pack-chk" value="${escapeHTML(pk.id)}" ${checked} />
          <div><strong>${escapeHTML(pk.label)}</strong><small>${escapeHTML(pk.description)}</small></div>
        </label>`;
      })
      .join("");
    const hfControls = (cat.high_freq_params || [])
      .filter((p) => !p.requires_pack || activeSet.has(p.requires_pack))
      .map((p) => {
        const curVal = getFlatVal(resolvedCache.resolved, p.key);
        if (p.type === "boolean") {
          return `<label class="switch-inline wb-check-slot"><span class="memory-switch"><input type="checkbox" role="switch" class="cp-hf" data-key="${escapeHTML(p.key)}" data-type="boolean" ${curVal ? "checked" : ""} /><span aria-hidden="true"></span></span>${escapeHTML(p.label)}</label>`;
        }
        if (p.type === "enum") {
          const opts = Object.entries(p.choices || {})
            .map(([ck, cl]) => `<option value="${escapeHTML(ck)}" ${ck === curVal ? "selected" : ""}>${escapeHTML(cl)}</option>`)
            .join("");
          return `<label>${escapeHTML(p.label)}<select class="cp-hf" data-key="${escapeHTML(p.key)}" data-type="enum">${opts}</select></label>`;
        }
        const step = p.type === "integer" ? "1" : "any";
        return `<label>${escapeHTML(p.label)}<input type="number" class="cp-hf" data-key="${escapeHTML(p.key)}" data-type="${escapeHTML(p.type)}" step="${step}" value="${curVal ?? p.default}" /></label>`;
      })
      .join("");
    const diffCount = Object.keys(resolvedCache.diff_vs_base || {}).length;
    packsView.innerHTML = `<div class="feature-pack-grid">${packCards}</div>
      <div class="editor-subhead">
        <span>高频微调参数</span>
        <span class="wb-muted-sm">仅显示已开启能力对应项</span>
        <span class="badge ${diffCount ? "running" : ""}">相对基线变更 ${diffCount} 项</span>
      </div>
      <div class="hf-params-grid">${hfControls}</div>`;

    packsView.querySelectorAll(".cp-pack-chk").forEach((chk) => {
      chk.onchange = async () => {
        const nextPacks = [...packsView.querySelectorAll(".cp-pack-chk:checked")].map((el) => el.value);
        try {
          await syncResolved({ ...state, feature_packs: nextPacks });
        } catch (e) {
          errEl.textContent = e.message;
          renderPacksView();
        }
      };
    });
    packsView.querySelectorAll(".cp-hf").forEach((el) => {
      el.onchange = async () => {
        const key = el.dataset.key;
        const kind = el.dataset.type;
        const val = kind === "boolean" ? el.checked : kind === "integer" ? parseInt(el.value, 10) : kind === "number" ? Number(el.value) : el.value;
        try {
          await syncResolved({ ...state, overrides: { ...state.overrides, [key]: val } });
        } catch (e) {
          errEl.textContent = e.message;
        }
      };
    });
  }

  function renderCanvasView() {
    canvasView.innerHTML = `<p class="help wb-help-flush">画布实时映射当前纯方法配置；用于查看插件拓扑、替换实现或检查组件依赖（改动在切换层级或保存时自动同步）。</p><div id="cp-canvas-host"></div>`;
    const host = canvasView.querySelector("#cp-canvas-host");
    canvasHandle = null;
    canvasDirty = false;
    if (typeof mountPluginCanvas === "function" && cat.sdk_canvas) {
      canvasHandle = mountPluginCanvas(host, cat.sdk_canvas, cat.engines || {}, resolvedCache.sdk_profile, state.engine, existing?.id || "canonical", false);
      host.addEventListener("profilechange", () => {
        canvasDirty = true;
        editorDirty = true;
      });
    } else {
      host.innerHTML = '<p class="wb-empty-note">画布组件未加载，请使用 Level 1 或 Level 3 YAML 视图。</p>';
    }
  }

  function renderYamlView() {
    const text = yamlMode === "diff" ? resolvedCache.diff_yaml : resolvedCache.full_yaml;
    yamlDirty = false;
    yamlView.innerHTML = `<div class="rowhead">
      <div class="kind-pills" role="group">
        <button type="button" id="cp-yaml-diff" aria-pressed="${yamlMode === "diff"}">仅看相对基线 Diff</button>
        <button type="button" id="cp-yaml-full" aria-pressed="${yamlMode === "full"}">完整纯方法 YAML</button>
      </div>
      ${yamlMode === "full" ? '<button type="button" id="cp-yaml-apply">&uarr; 应用完整 YAML 到能力开关</button>' : '<span class="wb-muted-sm">切换至「完整纯方法 YAML」可反向编辑</span>'}
    </div>
    <textarea id="cp-yaml-text" class="wb-textarea" rows="14" spellcheck="false" ${yamlMode === "diff" ? "readonly" : ""}>${escapeHTML(text || "")}</textarea>`;
    const yamlTa = yamlView.querySelector("#cp-yaml-text");
    if (yamlMode === "full" && yamlTa) {
      yamlTa.addEventListener("input", () => {
        yamlDirty = true;
        editorDirty = true;
      });
    }
    yamlView.querySelector("#cp-yaml-diff").onclick = async () => {
      if (yamlDirty) {
        try { await flushActiveLevelEdits(); } catch (e) { errEl.textContent = e.message; return; }
      }
      yamlMode = "diff";
      renderYamlView();
    };
    yamlView.querySelector("#cp-yaml-full").onclick = () => { yamlMode = "full"; renderYamlView(); };
    const applyBtn = yamlView.querySelector("#cp-yaml-apply");
    if (applyBtn) {
      applyBtn.onclick = async () => {
        errEl.textContent = "";
        applyBtn.disabled = true;
        try {
          yamlDirty = true;
          const ok = await flushActiveLevelEdits();
          if (ok) notify("YAML 已同步至能力开关与画布");
        } catch (e) {
          errEl.textContent = e.message;
        } finally {
          applyBtn.disabled = false;
        }
      };
    }
  }

  function renderActiveLevel() {
    packsView.hidden = activeLevel !== "packs";
    canvasView.hidden = activeLevel !== "canvas";
    yamlView.hidden = activeLevel !== "yaml";
    if (activeLevel === "packs") renderPacksView();
    else if (activeLevel === "canvas") renderCanvasView();
    else renderYamlView();
  }

  container.querySelector("#cp-level-pills").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button[data-clevel]");
    if (!btn || btn.dataset.clevel === activeLevel) return;
    errEl.textContent = "";
    try {
      await flushActiveLevelEdits();
    } catch (e) {
      errEl.textContent = e.message;
      return;
    }
    activeLevel = btn.dataset.clevel;
    container.querySelectorAll("#cp-level-pills button").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
    renderActiveLevel();
  });
  const cpForm = container.querySelector("#cp-form");
  cpForm.addEventListener("input", () => { editorDirty = true; });
  container.querySelector("#cp-cutoff").onchange = async () => {
    errEl.textContent = "";
    try {
      await flushActiveLevelEdits();
      await syncResolved(state);
    } catch (e) {
      errEl.textContent = e.message;
    }
  };
  container.querySelector("#cp-preset").onchange = async (ev) => {
    const preset = (cat.base_presets || []).find((p) => p.id === ev.target.value);
    if (!preset) return;
    errEl.textContent = "";
    try {
      await syncResolved({
        ...state,
        base_preset: preset.id,
        feature_packs: [...(preset.feature_packs || [])],
        overrides: { ...(preset.overrides || {}) },
      });
    } catch (e) {
      errEl.textContent = e.message;
    }
  };
  container.querySelector("#cp-engine").onchange = async (ev) => {
    errEl.textContent = "";
    try {
      await flushActiveLevelEdits();
      await syncResolved({ ...state, engine: ev.target.value });
    } catch (e) {
      errEl.textContent = e.message;
    }
  };
  container.querySelector("#cp-access").onchange = async (ev) => {
    errEl.textContent = "";
    try {
      await flushActiveLevelEdits();
      await syncResolved({ ...state, access_mode: ev.target.value });
    } catch (e) {
      errEl.textContent = e.message;
    }
  };
  container.querySelector("#cp-cancel").onclick = onCancel;
  container.querySelector("#cp-cancel-foot").onclick = onCancel;
  cpForm.onsubmit = async (ev) => {
    ev.preventDefault();
    errEl.textContent = "";
    const subBtn = cpForm.querySelector('button[type="submit"]');
    if (subBtn) subBtn.disabled = true;
    try {
      const synced = await flushActiveLevelEdits();
      if (!synced) return;
      const cutoffVal = Number(container.querySelector("#cp-cutoff").value);
      const payload = preserveRoutineMeta({
        name: container.querySelector("#cp-name").value.trim(),
        description: container.querySelector("#cp-desc").value.trim(),
        subject_id: "agent_memory",
        cutoff: cutoffVal,
        daily_routine: container.querySelector("#cp-routine").checked,
        method: state,
      }, cutoffVal);
      const url = isEdit ? `/api/system-profiles/${encodeURIComponent(existing.id)}` : "/api/system-profiles";
      await api(url, payload);
      if (!isCurrent()) return;
      editorDirty = false;
      notify("记忆方案已保存");
      await onSaved();
    } catch (e) {
      errEl.textContent = e.message;
    } finally {
      if (subBtn) subBtn.disabled = false;
    }
  };
  renderActiveLevel();
};

/* =========================================================================
 * Phase 66: 1D Safe Variant Sweep Controls in #/launch
 * ========================================================================= */
let _activeSweepState = null;

window.mountSweepControls = function mountSweepControls(slot, { selectedProfileIds, onChange }) {
  if (!slot) return;
  _activeSweepState = null;
  slot.innerHTML = `<details class="runtime-fold" id="launch-sweep-fold">
    <summary>1D 参数扫描变体（可选 · 基于单个方案自动展开对比套件）</summary>
    <div class="form-row">
      <label class="switch-inline wb-check-slot"><span class="memory-switch"><input type="checkbox" role="switch" id="sw-enable" /><span aria-hidden="true"></span></span>启用 1D 参数扫描</label>
      <label>参数键名
        <select id="sw-key">
          <option value="cutoff">cutoff（检索深度 Top K）</option>
          <option value="fuser.default.target">fuser.default.target（融合算法）</option>
          <option value="fuser.default.params.fusion_rrf_k">fuser.default.params.fusion_rrf_k（RRF k）</option>
          <option value="evolver.default.params.dedup_medium_similarity">evolver.default.params.dedup_medium_similarity</option>
        </select>
      </label>
      <label>候选值（逗号分隔，2–8 个）
        <input type="text" id="sw-values" placeholder="如 10, 20, 50" />
      </label>
    </div>
    <div class="wb-action-bar">
      <button type="button" id="sw-preview-btn">校验并预览变体</button>
      <span id="sw-status" class="wb-status-inline" role="status"></span>
    </div>
    <div id="sw-preview-list"></div>
  </details>`;

  const enChk = slot.querySelector("#sw-enable");
  const keySel = slot.querySelector("#sw-key");
  const valsInp = slot.querySelector("#sw-values");
  const stEl = slot.querySelector("#sw-status");
  const listEl = slot.querySelector("#sw-preview-list");

  function parseSweepValues(raw, key) {
    return raw.split(",").map((s) => s.trim()).filter(Boolean).map((tok) => {
      if (tok === "true") return true;
      if (tok === "false") return false;
      if (key === "cutoff" || key.endsWith("_k")) {
        const n = Number(tok);
        if (Number.isInteger(n)) return n;
      }
      if (/^-?\d+(\.\d+)?$/.test(tok)) return Number(tok);
      return tok;
    });
  }

  function syncState() {
    if (!enChk.checked) {
      _activeSweepState = null;
      if (typeof onChange === "function") onChange();
      return;
    }
    const key = keySel.value;
    const vals = parseSweepValues(valsInp.value, key);
    _activeSweepState = vals.length >= 2 ? { param_key: key, values: vals } : null;
    if (typeof onChange === "function") onChange();
  }

  enChk.onchange = syncState;
  keySel.onchange = syncState;
  valsInp.oninput = syncState;

  slot.querySelector("#sw-preview-btn").onclick = async () => {
    stEl.textContent = "";
    listEl.innerHTML = "";
    const pids = selectedProfileIds();
    if (pids.length !== 1) {
      stEl.textContent = "请先在左侧恰好勾选 1 个基准记忆方案。";
      return;
    }
    const key = keySel.value;
    const vals = parseSweepValues(valsInp.value, key);
    try {
      const res = await api("/api/launch/sweep-preview", {
        profile_id: pids[0],
        param_key: key,
        values: vals,
      });
      enChk.checked = true;
      _activeSweepState = { param_key: key, values: vals };
      if (typeof onChange === "function") onChange();
      stEl.textContent = `校验通过：将展开为 ${res.variants.length} 个变体方案。`;
      listEl.innerHTML = `<div class="tablewrap wb-mt-12"><table>
        <thead><tr><th class="col-fit">#</th><th>变体名称</th><th class="col-fit">参数值</th><th class="col-fit">指纹</th></tr></thead>
        <tbody>${res.variants.map((v) => `<tr><td class="col-fit">${v.index + 1}</td><td class="cell-wrap">${escapeHTML(v.label)}</td><td class="col-fit"><code>${escapeHTML(JSON.stringify(v.value))}</code></td><td class="col-fit"><code>${escapeHTML(shortFp(v.config_fingerprint))}</code>${v.duplicate ? ' <span class="badge">等效</span>' : ""}</td></tr>`).join("")}</tbody>
      </table></div>`;
    } catch (e) {
      stEl.textContent = `校验失败：${e.message}`;
    }
  };
};

window.collectSweepPayload = function collectSweepPayload() {
  return _activeSweepState;
};

/* =========================================================================
 * Phase 67: Static SUT Schema, daily_prune, and Alert Webhook in #/environments
 * ========================================================================= */
window.mountEnvironmentOpsPanels = async function mountEnvironmentOpsPanels(envGrid) {
  if (!envGrid) return;
  const host = document.createElement("div");
  host.className = "env-ops-grid";
  envGrid.appendChild(host);

  const [schemaRes, alertRes] = await Promise.allSettled([
    api("/api/sut-schema"),
    api("/api/alerts/policy"),
  ]);
  if (!host.isConnected) return;

  const sc = schemaRes.status === "fulfilled" ? schemaRes.value : null;
  const ap = alertRes.status === "fulfilled" ? alertRes.value : {
    enabled: false, webhook_url: "", max_score_drop_pct: 3.0, max_retrieval_p95_increase_pct: 25.0, notify_on_judge_change: true,
  };

  const schemaBadge = sc?.source === "sut_file"
    ? '<span class="badge succeeded">SUT 静态 Schema</span>'
    : '<span class="badge">内置 Schema 回退</span>';

  host.innerHTML = `
    <section class="panel ops-span-full">
      <div class="rowhead">
        <h2>SUT 静态配置 Schema 自省（零代码执行）</h2>
        ${schemaBadge}
      </div>
      <p class="help wb-help-flush">
        ${sc
          ? `来源：<code>${escapeHTML(sc.schema_file || "bundled")}</code> · 已纳管参数 <strong>${sc.parameter_count}</strong> 项（SUT 扩展新增 ${sc.extra_parameter_count} 项）${sc.fallback_reason ? ` · ${escapeHTML(sc.fallback_reason)}` : ""}`
          : "无法读取 SUT Schema 元信息"}
      </p>
    </section>

    <section class="panel">
      <div class="rowhead">
        <h2>历史产物与存储清理（daily_prune）</h2>
      </div>
      <p class="help wb-help-top">安全回收超期重型中间产物，永久保留全部 daily_eval_report / daily-summary / daily-trend。</p>
      <div class="form-row">
        <label>保留最近天数（keep_days）<input type="number" id="ops-keep-days" value="7" min="1" max="365" /></label>
      </div>
      <label class="switch-inline wb-check-block"><span class="memory-switch"><input type="checkbox" role="switch" id="ops-skip-backend" checked /><span aria-hidden="true"></span></span>仅清理磁盘重型中间产物（跳过在线后端连接）</label>
      <div class="wb-action-bar">
        <button type="button" id="ops-prune-dry">预览可清理空间（Dry-Run）</button>
        <button type="button" class="danger-btn" id="ops-prune-apply">执行清理（Apply）</button>
        <span id="ops-prune-status" class="wb-status-inline" role="status"></span>
      </div>
      <pre id="ops-prune-out" class="wb-pre" hidden></pre>
    </section>

    <section class="panel">
      <div class="rowhead">
        <h2>回归门禁与 Webhook 告警</h2>
        <span class="badge ${ap.enabled ? "succeeded" : ""}" id="ops-alert-badge">${ap.enabled ? "已启用" : "未启用"}</span>
      </div>
      <form id="ops-alert-form">
        <label class="switch-inline wb-check-block"><span class="memory-switch"><input type="checkbox" role="switch" id="ops-alert-enabled" ${ap.enabled ? "checked" : ""} /><span aria-hidden="true"></span></span>启用每日例行回归 Webhook 推送</label>
        <div class="form-row">
          <label>Webhook URL（HTTP/HTTPS）<input type="url" id="ops-alert-url" value="${escapeHTML(ap.webhook_url || "")}" placeholder="https://hooks.example.com/..." /></label>
        </div>
        <div class="form-row">
          <label>均分退化阈值（pp）<input type="number" id="ops-alert-drop" step="0.1" min="0.1" max="50" value="${ap.max_score_drop_pct ?? 3.0}" /></label>
          <label>检索 P95 退化阈值（%）<input type="number" id="ops-alert-p95" step="1" min="5" max="200" value="${ap.max_retrieval_p95_increase_pct ?? 25.0}" /></label>
        </div>
        <label class="switch-inline wb-check-block"><span class="memory-switch"><input type="checkbox" role="switch" id="ops-alert-judge" ${ap.notify_on_judge_change !== false ? "checked" : ""} /><span aria-hidden="true"></span></span>Judge 模型变更时触发提醒</label>
        <div class="wb-action-bar">
          <button type="submit" class="primary">保存告警策略</button>
          <span id="ops-alert-status" class="wb-status-inline" role="status"></span>
        </div>
      </form>
    </section>`;

  const pruneStatus = host.querySelector("#ops-prune-status");
  const pruneOut = host.querySelector("#ops-prune-out");
  const pruneDryBtn = host.querySelector("#ops-prune-dry");
  const pruneApplyBtn = host.querySelector("#ops-prune-apply");
  async function runPrune(applyFlag) {
    if (applyFlag && !window.confirm("确认执行清理？将回收超期重型中间产物（全部正式报告永久保留）。")) return;
    if (pruneDryBtn) pruneDryBtn.disabled = true;
    if (pruneApplyBtn) pruneApplyBtn.disabled = true;
    pruneStatus.textContent = applyFlag ? "正在执行清理..." : "正在扫描可回收空间...";
    try {
      const res = await api("/api/maintenance/prune", {
        keep_days: parseInt(host.querySelector("#ops-keep-days").value, 10) || 7,
        apply: applyFlag,
        skip_backend: host.querySelector("#ops-skip-backend").checked,
      });
      if (!host.isConnected) return;
      const t = res.totals || {};
      const bytes = t.reclaimed_bytes ?? t.bytes_reclaimable ?? t.bytes_freed ?? 0;
      const mb = (bytes / (1024 * 1024)).toFixed(2);
      pruneStatus.textContent = `${applyFlag ? "清理完成" : "预览完成"}：扫描 ${t.runs_inspected || 0} 个目录，过期 ${(res.expired_dates || []).length} 天，约 ${mb} MiB。`;
      pruneOut.hidden = false;
      pruneOut.textContent = JSON.stringify({ mode: res.mode, cutoff_date: res.cutoff_date, expired_dates: res.expired_dates, totals: t }, null, 2);
    } catch (e) {
      if (host.isConnected) pruneStatus.textContent = `失败：${e.message}`;
    } finally {
      if (pruneDryBtn) pruneDryBtn.disabled = false;
      if (pruneApplyBtn) pruneApplyBtn.disabled = false;
    }
  }
  pruneDryBtn.onclick = () => runPrune(false);
  pruneApplyBtn.onclick = () => runPrune(true);

  const alertForm = host.querySelector("#ops-alert-form");
  alertForm.onsubmit = async (ev) => {
    ev.preventDefault();
    const st = host.querySelector("#ops-alert-status");
    const subBtn = alertForm.querySelector('button[type="submit"]');
    st.textContent = "";
    if (subBtn) subBtn.disabled = true;
    try {
      const saved = await api("/api/alerts/policy", {
        enabled: host.querySelector("#ops-alert-enabled").checked,
        webhook_url: host.querySelector("#ops-alert-url").value.trim(),
        max_score_drop_pct: Number(host.querySelector("#ops-alert-drop").value),
        max_retrieval_p95_increase_pct: Number(host.querySelector("#ops-alert-p95").value),
        notify_on_judge_change: host.querySelector("#ops-alert-judge").checked,
      });
      if (!host.isConnected) return;
      const badge = host.querySelector("#ops-alert-badge");
      badge.textContent = saved.enabled ? "已启用" : "未启用";
      badge.className = `badge ${saved.enabled ? "succeeded" : ""}`;
      st.textContent = "已保存，下次例行评测自动生效。";
      notify("告警策略已保存");
    } catch (e) {
      if (host.isConnected) st.textContent = `保存失败：${e.message}`;
    } finally {
      if (subBtn) subBtn.disabled = false;
    }
  };
};
