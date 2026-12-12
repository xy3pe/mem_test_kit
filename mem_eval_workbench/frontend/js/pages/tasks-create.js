// 4-dimension Run Launcher (#/launch): single task, multi-profile suite, 1D sweep, targeted query_ids.
import { api, getDefaults } from "../core/api.js";
import { header, notify } from "../core/dom.js";
import { escapeHTML, shortFp, SUBJECT_LABELS, summarizeMethod } from "../core/format.js";
import { getMain, state } from "../core/state.js";
import { mountSampleEditor, mountTargetedPicker, parseTargetedIds } from "../components/sample-editor.js";
import { collectSweepPayload, mountSweepControls } from "../components/sweep-controls.js";
import { fetchPlans, launchModes, planBadges } from "../components/routine-plans.js";
import { showRoutineLaunch } from "./tasks-routine-launch.js";

export async function launchPage(gen, query, defaultsP) {
  const main = getMain();
  const params = new URLSearchParams(query || "");
  const planId = params.get("plan") || "";
  const [plansResp, spRes] = await Promise.all([
    fetchPlans(), planId ? null : api("/api/system-profiles"), defaultsP || getDefaults(),
  ]);
  if (gen !== state.generation) return;
  if (planId) return showRoutineLaunch(main, gen, plansResp, planId);
  const sysProfiles = spRes.profiles || [];
  const preselectedIds = new Set((params.get("profiles") || "").split(",").filter(Boolean));
  if (!preselectedIds.size && sysProfiles.length) preselectedIds.add(sysProfiles[0].id);

  const sampleCatalog = state.settings?.samples || {};
  const defaultWorkers = Number(state.settings?.default_workers) || 32;
  const presetSample = params.get("sample") || (sampleCatalog.extended ? "extended" : "mini");
  const initialQueryIds = parseTargetedIds(params.get("query_ids") || "");
  const evalSetId = params.get("eval_set_id") || "";
  const isTargetedInit = Boolean(initialQueryIds.length || evalSetId);
  let subjFilter = "all";

  main.innerHTML =
    header(
      "发起评测",
      "选择一个记忆方案可启动单任务或参数扫描，选择多个可对比评测。模型由各方案的 LLM 组件指定。",
      '<a class="btn" href="#/configs">管理记忆方案</a>',
      "发起评测",
    ) +
    launchModes(plansResp, "") +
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
            <div id="launch-selected-chips" class="launch-selected-chips" aria-live="polite"></div>
            <div id="launch-profile-list" class="launch-profile-list"></div>
          </section>

          <section class="panel">
            <div class="rowhead">
              <h2 class="wb-step-title"><span class="wb-step-num">2</span>评测题集</h2>
              <output id="launch-sample-count" aria-live="polite"></output>
            </div>
            <div id="launch-sample-editor"></div>
            <div id="launch-targeted-wrap" ${isTargetedInit ? "" : "hidden"}>
              <div id="launch-targeted-picker"></div>
              <div class="wb-action-bar">
                <button type="button" id="launch-preview-targeted">预估题量与对话历史数</button>
                <span id="launch-targeted-summary" class="wb-status-inline" role="status"></span>
              </div>
            </div>
          </section>
        </div>

        <div class="launch-col">
          <section class="panel" id="launch-sut-panel">
            <div class="rowhead">
              <h2 class="wb-step-title"><span class="wb-step-num">3</span>代码来源（SUT）</h2>
              <span class="wb-muted-sm">仅作用于 Agent Memory</span>
            </div>
            <p id="launch-sut-inactive-note" class="wb-empty-note" hidden>当前已选方案不含 Agent Memory，无需配置 SUT 代码来源。</p>
            <div id="launch-sut-body">
              <div class="sut-mode-row">
                <label class="radio-inline"><input type="radio" name="launch_sut_mode" value="official" checked /> <span>官方 mem2.0（<code>${escapeHTML((state.settings?.revision || "").slice(0, 12) || "默认")}</code>）</span></label>
                <label class="radio-inline"><input type="radio" name="launch_sut_mode" value="custom" /> <span>Fork 分支 / PR 链接</span></label>
              </div>
              <div id="launch-sut-custom" hidden>
                <div class="form-row">
                  <label>仓库地址（可选，留空用官方仓）
                    <input type="text" id="launch-sut-repo" placeholder="https://gitcode.com/openJiuwen/agent-memory.git" />
                  </label>
                  <label>分支 / PR 号或链接
                    <input type="text" id="launch-sut-ref" placeholder="如 feat/xxx、PR#559 或直接粘贴 PR 链接" />
                  </label>
                </div>
                <div class="wb-action-bar">
                  <button type="button" id="launch-verify-ref">校验分支 / PR</button>
                  <span id="launch-ref-status" class="wb-status-inline" role="status"></span>
                </div>
              </div>
            </div>
          </section>

          <section class="panel">
            <div class="rowhead">
              <h2 class="wb-step-title"><span class="wb-step-num">4</span>运行参数</h2>
            </div>
            <label id="launch-name-wrap">任务名称（可选）
              <input type="text" id="launch-name" placeholder="留空沿用所选记忆方案名" />
            </label>
            <details class="runtime-fold">
              <summary id="launch-runtime-summary">运行与存储参数（shared_ro 只读缓存 · ephemeral-docker）</summary>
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
                  <input type="number" id="launch-workers" value="${defaultWorkers}" min="1" max="40" />
                </label>
                <label id="launch-deadline-wrap" hidden>批次截止时间（多方案可选，HH:MM）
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
  const selectedChipsHost = document.getElementById("launch-selected-chips");
  const sutPanel = document.getElementById("launch-sut-panel");
  const sutBody = document.getElementById("launch-sut-body");
  const sutInactiveNote = document.getElementById("launch-sut-inactive-note");
  const nameWrap = document.getElementById("launch-name-wrap");
  const deadlineWrap = document.getElementById("launch-deadline-wrap");
  const modeBadge = document.getElementById("launch-mode-badge");
  const barText = document.getElementById("launch-bar-text");
  const submitBtn = document.getElementById("launch-submit");
  const errEl = document.getElementById("launch-error");
  const targetedWrap = document.getElementById("launch-targeted-wrap");
  const targetedSummary = document.getElementById("launch-targeted-summary");
  const runtimeSummary = document.getElementById("launch-runtime-summary");
  const cacheScopeSel = document.getElementById("launch-cache-scope");
  const backendModeSel = document.getElementById("launch-backend-mode");

  function syncRuntimeSummary() {
    const scopeLabels = { shared_ro: "shared_ro 只读缓存", shared: "shared 共享读写", isolated: "isolated 独立缓存" };
    runtimeSummary.textContent = `运行与存储参数（${scopeLabels[cacheScopeSel.value] || cacheScopeSel.value} · ${backendModeSel.value}）`;
  }
  cacheScopeSel.onchange = syncRuntimeSummary;
  backendModeSel.onchange = syncRuntimeSummary;
  syncRuntimeSummary();

  const selectedIds = new Set(preselectedIds);
  const selectedProfiles = () => sysProfiles.filter((p) => selectedIds.has(p.id));
  const selectedProfileIds = () => selectedProfiles().map((p) => p.id);
  let sweepCtl = null;
  let submitting = false;
  let selection = null;
  let targetedRevision = 0;

  const targetedPicker = mountTargetedPicker(document.getElementById("launch-targeted-picker"), state.settings, initialQueryIds, () => {
    targetedRevision++;
    targetedSummary.textContent = "";
    updateSummaryBar();
  });
  const collectSample = mountSampleEditor(document.getElementById("launch-sample-editor"), state.settings, presetSample, {
    output: document.getElementById("launch-sample-count"),
    targetedPanel: targetedWrap,
    startTargeted: isTargetedInit,
    presetKeys: Object.keys(sampleCatalog).filter((k) => k !== "full"),
    onChange(st) { selection = st; updateSummaryBar(); },
  });

  function renderSelectedChips() {
    const picked = selectedProfiles();
    if (!picked.length) {
      selectedChipsHost.innerHTML = '<span class="wb-muted-xs">尚未勾选记忆方案</span>';
      return;
    }
    selectedChipsHost.innerHTML =
      `<span class="launch-chips-label">已选 ${picked.length} 个方案：</span>` +
      picked
        .map((p) => {
          const hidden = subjFilter !== "all" && p.subject_id !== subjFilter;
          return `<span class="launch-selected-chip${hidden ? " is-filtered-out" : ""}">
            <span>${escapeHTML(p.name)}</span>
            ${hidden ? '<span class="launch-chip-hidden">当前筛选隐藏</span>' : ""}
            <button type="button" data-unselect-profile="${escapeHTML(p.id)}" aria-label="取消选择 ${escapeHTML(p.name)}">×</button>
          </span>`;
        })
        .join("");
    selectedChipsHost.querySelectorAll("button[data-unselect-profile]").forEach((b) => {
      b.onclick = () => { selectedIds.delete(b.dataset.unselectProfile); renderProfileCards(); updateSummaryBar(); };
    });
  }

  function renderProfileCards() {
    renderSelectedChips();
    const visible = sysProfiles.filter((p) => subjFilter === "all" || p.subject_id === subjFilter);
    if (!visible.length) {
      listHost.innerHTML = '<p class="wb-empty-note">当前筛选下暂无记忆方案，请前往 <a href="#/configs">配置管理</a> 创建。</p>';
      return;
    }
    listHost.innerHTML = visible
      .map(
        (p) => `<label class="launch-profile-card">
          <input type="checkbox" name="launch_profile" value="${escapeHTML(p.id)}" ${selectedIds.has(p.id) ? "checked" : ""} />
          <div class="launch-profile-body">
            <div class="launch-profile-title">
              <strong>${escapeHTML(p.name)}</strong>
              <span class="badge">${escapeHTML(SUBJECT_LABELS[p.subject_id] || p.subject_id)}</span>
              ${planBadges(p, plansResp)}
              <code title="纯方法指纹">${escapeHTML(shortFp(p.config_fingerprint))}</code>
              <span class="wb-muted-xs">v${p.revision || 1}</span>
            </div>
            <div class="launch-profile-meta">${escapeHTML(summarizeMethod(p))}</div>
          </div>
        </label>`,
      )
      .join("");
    listHost.querySelectorAll('input[name="launch_profile"]').forEach((el) => {
      el.onchange = () => {
        if (el.checked) selectedIds.add(el.value);
        else selectedIds.delete(el.value);
        renderSelectedChips();
        updateSummaryBar();
      };
    });
  }

  function updateSummaryBar() {
    if (!selection) return;
    const picked = selectedProfiles();
    const ids = picked.map((p) => p.id);
    sweepCtl?.syncSelection?.(picked);
    const sw = collectSweepPayload();
    const isBatchMode = ids.length > 1 || Boolean(sw && ids.length === 1);
    const hasAgentMemory = picked.some((p) => p.subject_id === "agent_memory");
    nameWrap.hidden = isBatchMode;
    deadlineWrap.hidden = !isBatchMode;
    const showSut = picked.length === 0 || hasAgentMemory;
    sutBody.hidden = !showSut;
    sutInactiveNote.hidden = showSut;
    sutPanel.classList.toggle("launch-panel-muted", !showSut);

    const targeted = selection.view === "targeted";
    const count = targeted ? targetedPicker.ids().length : selection.count;
    const sampleName = targeted ? "定向题单" : sampleCatalog[selection.preset]?.label || "自选题集";
    if (sw && ids.length === 1) {
      modeBadge.textContent = `参数扫描（${sw.values.length} 变体）`;
      submitBtn.textContent = `启动 ${sw.values.length} 变体参数扫描`;
    } else if (ids.length > 1) {
      modeBadge.textContent = `对比实验（${ids.length} 方案）`;
      submitBtn.textContent = `启动 ${ids.length} 方案对比实验`;
    } else if (ids.length === 1) {
      modeBadge.textContent = "单任务评测";
      submitBtn.textContent = "启动单任务评测";
    } else {
      modeBadge.textContent = "未选方案";
      submitBtn.textContent = "请至少选择 1 个方案";
    }
    submitBtn.disabled = submitting || ids.length === 0 || count === 0;
    barText.textContent = count ? `${sampleName}（${count} 题）` : targeted ? "请选择题目或输入 ID" : "请至少选择一组评测样本";
  }

  document.getElementById("launch-subj-pills").addEventListener("click", (ev) => {
    const b = ev.target.closest("button[data-sf]");
    if (!b) return;
    subjFilter = b.dataset.sf;
    document.querySelectorAll("#launch-subj-pills button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    renderProfileCards();
  });
  form.querySelectorAll('input[name="launch_sut_mode"]').forEach((el) => {
    el.onchange = () => { document.getElementById("launch-sut-custom").hidden = el.value !== "custom" || !el.checked; };
  });
  document.getElementById("launch-verify-ref").onclick = async () => {
    const st = document.getElementById("launch-ref-status");
    st.textContent = "正在校验...";
    try {
      const res = await api("/api/daily/resolve-ref", {
        repo_url: document.getElementById("launch-sut-repo").value.trim(),
        ref: document.getElementById("launch-sut-ref").value.trim(),
      });
      st.textContent = `校验通过：${res.short_commit || res.commit || ""} (${res.ref || ""})`;
    } catch (e) { st.textContent = `校验失败：${e.message}`; }
  };

  async function previewTargeted() {
    const revision = targetedRevision;
    const qids = targetedPicker.ids();
    if (!qids.length) { targetedSummary.textContent = "请输入至少一个 query_id。"; return; }
    targetedSummary.textContent = "正在解析题单...";
    try {
      const res = await api("/api/eval-sets/preview", { query_ids: qids });
      if (gen !== state.generation || revision !== targetedRevision || !targetedSummary.isConnected) return;
      if (!res.catalog_available) { targetedSummary.textContent = "题库不可用，暂时无法预估对话历史数。"; return; }
      const missingTxt = res.missing_ids?.length ? `（未找到 ${res.missing_ids.length} 题）` : "";
      targetedSummary.textContent = `命中 ${res.query_count} 题 / 涉及 ${res.history_count} 段对话历史${missingTxt}`;
    } catch (e) {
      if (gen === state.generation && revision === targetedRevision && targetedSummary.isConnected) {
        targetedSummary.textContent = `预估失败：${e.message}`;
      }
    }
  }
  document.getElementById("launch-preview-targeted").onclick = previewTargeted;

  if (evalSetId) {
    try {
      const es = await api(`/api/eval-sets/${encodeURIComponent(evalSetId)}`);
      if (gen !== state.generation || !targetedWrap.isConnected) return;
      if (!targetedRevision && Array.isArray(es.query_ids) && es.query_ids.length) {
        targetedPicker.setIds(es.query_ids);
        previewTargeted();
      }
    } catch { /* ignore missing eval set */ }
  } else if (initialQueryIds.length) {
    previewTargeted();
  }

  sweepCtl = mountSweepControls(document.getElementById("launch-sweep-slot"), {
    sysProfiles, selectedProfileIds, onChange: updateSummaryBar,
  });
  renderProfileCards();
  updateSummaryBar();

  form.onsubmit = async (ev) => {
    ev.preventDefault();
    if (submitting) return;
    errEl.textContent = "";
    const pids = selectedProfileIds();
    if (!pids.length) { errEl.textContent = "请至少勾选一个记忆方案。"; return; }
    let sampleSpec;
    if (selection.view === "targeted") {
      const qids = targetedPicker.ids();
      if (!qids.length) { errEl.textContent = "定向题单至少需要 1 个 query_id。"; return; }
      sampleSpec = { kind: "targeted", query_ids: qids };
    } else {
      try { sampleSpec = collectSample(); } catch (error) { errEl.textContent = error.message; return; }
    }
    const isCustomSut = form.querySelector('input[name="launch_sut_mode"]:checked')?.value === "custom";
    const sutSrc = isCustomSut
      ? { repo_url: document.getElementById("launch-sut-repo").value.trim(), ref: document.getElementById("launch-sut-ref").value.trim() }
      : { repo_url: "", ref: "" };
    const swEnabled = pids.length === 1 && Boolean(document.getElementById("sw-enable")?.checked);
    const swPayload = pids.length === 1 ? collectSweepPayload() : null;
    if (swEnabled && !swPayload) { errEl.textContent = "已启用 1D 参数扫描，请填写至少 2 个逗号分隔的取值（或关闭参数扫描）。"; return; }
    const isBatchMode = pids.length > 1 || Boolean(swPayload);
    const payload = {
      profile_ids: pids, sample: sampleSpec, sut_source: sutSrc,
      name: isBatchMode ? "" : document.getElementById("launch-name").value.trim(),
      deadline_at: isBatchMode ? document.getElementById("launch-deadline").value.trim() : "",
      runtime: {
        cache_scope: cacheScopeSel.value, backend_mode: backendModeSel.value,
        workers: Number(document.getElementById("launch-workers").value) || defaultWorkers,
      },
      service_keys: {
        api_key: document.getElementById("launch-api-key").value.trim(),
        reranker: document.getElementById("launch-rerank-key").value.trim(),
      },
    };
    if (swPayload) payload.sweep = swPayload;
    submitting = true;
    submitBtn.disabled = true;
    try {
      const res = await api("/api/launch", payload);
      if (res.mode === "single" && res.task?.id) { notify("单任务评测已启动"); location.hash = `#/task/${res.task.id}`; }
      else if (res.mode === "suite" && res.batch?.batch_id) { notify(swPayload ? "参数扫描已启动" : "对比实验已启动"); location.hash = `#/suite/${encodeURIComponent(res.batch.batch_id)}`; }
      else location.hash = "#/tasks";
    } catch (e) { errEl.textContent = e.message; }
    finally { submitting = false; updateSummaryBar(); }
  };
}
