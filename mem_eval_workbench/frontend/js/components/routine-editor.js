// Shared fields for editing a schedule or reviewing one manual run.
import { api } from "../core/api.js";
import { escapeHTML, opt } from "../core/format.js";

export function editorHtml({ plansResp, availTargets, manual = false }) {
  const recentSources = plansResp?.recent_sources || [];
  const defaultRepo = plansResp?.default_repo_url || "";
  const defaultRef = plansResp?.default_ref || "mem2.0";
  const targets = availTargets
    .map(
      (t) => `<label class="daily-target-item">
        <input type="checkbox" name="routine_target" value="${escapeHTML(t.id)}">
        <div><span>${escapeHTML(t.name || `${t.subject_name} · ${t.config_group}`)}${
          t.profile_id
            ? ` <a class="inline-edit-link" target="_blank" rel="noopener" href="#/profile-edit/${encodeURIComponent(t.profile_id)}">编辑方案 ↗</a>`
            : ""
        }</span>${t.description && t.description !== t.name ? `<small>${escapeHTML(t.description)}</small>` : ""}</div>
      </label>`,
    )
    .join("");
  const recent = recentSources
    .map(
      (s) =>
        `<button type="button" class="quick-chip" data-recent-repo="${escapeHTML(s.repo_url)}" data-recent-ref="${escapeHTML(s.ref)}">${escapeHTML(s.repo_label)}${s.ref ? ` @ ${escapeHTML(s.ref)}` : ""}</button>`,
    )
    .join("");
  return `<form id="routine-plan-form" class="routine-editor" hidden>
    <h3 id="routine-editor-title">定时评测</h3>
    ${manual ? "" : `<div class="schedule-status-strip">
      <label><span class="memory-switch"><input type="checkbox" role="switch" name="enabled"><span aria-hidden="true"></span></span>
        启用定时（上海时间 · <span id="routine-editor-days"></span>）</label>
    </div>`}
    <div class="daily-trigger-grid">
      <div>
        <div class="rowhead daily-subhead">
          <strong>评测目标</strong>
          <div class="quick-chips">
            <a class="quick-chip" href="#/configs">管理记忆方案 →</a>
            <button type="button" class="quick-chip" data-target-preset="saved">恢复已保存目标</button>
            <button type="button" class="quick-chip" data-target-preset="agent">仅 Agent Memory</button>
            <button type="button" class="quick-chip" data-target-preset="baseline">仅 baseline_top50</button>
          </div>
        </div>
        <div class="daily-target-list">${targets}</div>
      </div>
      <div>
        <div class="sut-source-head">
          <strong>Agent Memory 代码来源</strong>
          <div class="sut-mode-tabs" role="group" aria-label="代码来源模式">
            <button type="button" data-sut-mode="branch" aria-pressed="true">官方 / Fork 分支</button>
            <button type="button" data-sut-mode="mr" aria-pressed="false">PR 号 / 链接</button>
          </div>
        </div>
        <div class="quick-chips" id="routine-recent-chips">
          <button type="button" class="quick-chip" data-recent-repo="${escapeHTML(defaultRepo)}" data-recent-ref="${escapeHTML(defaultRef)}">官方 mem2.0</button>${recent}
        </div>
        <div class="daily-remote-stack">
          <label id="routine-repo-wrap">代码仓库 URL<input type="text" name="sut_repo" placeholder="${escapeHTML(defaultRepo)}"></label>
          <div class="sched-ref-row">
            <label><span id="routine-ref-label">分支 / Commit</span><input type="text" name="sut_ref"></label>
            <button type="button" id="routine-resolve-btn">校验</button>
          </div>
          <p class="sut-resolve-result" id="routine-resolve-result" aria-live="polite"></p>
        </div>
        <div class="daily-schedule-times">
          ${manual ? "" : '<label>触发时间<input type="text" name="trigger_at" placeholder="00:00" required></label>'}
          <label>截止时间（上海时间，留空不限时）<input type="text" name="deadline_at" placeholder="不限时"></label>
          <label>评测题集<select name="sampling_preset"></select></label>
        </div>
        <div class="schedule-update-checks">
          <label><input type="checkbox" name="update_kit">运行前更新 mem_test_kit</label>
          <label><input type="checkbox" name="update_competitors">更新竞品仓</label>
        </div>
      </div>
    </div>
    <div class="daily-trigger-foot">
      <span class="help" id="routine-selection" aria-live="polite"></span>
      <div class="actions">
        <span class="formerror" role="alert" id="routine-editor-err"></span>
        ${manual
          ? '<a class="btn" href="#/tasks?schedule=1">返回定时评测</a><span id="routine-run-hint" class="help">检查批次状态中…</span><button type="submit" class="primary" id="routine-editor-run" hidden>立即运行</button>'
          : '<button type="button" id="routine-editor-cancel">取消</button><button type="submit" class="primary" id="routine-editor-save">保存定时设置</button>'}
      </div>
    </div>
  </form>`;
}

export function bindEditor(main, { plansResp, availTargets, manual = false, submit }) {
  const form = main.querySelector("#routine-plan-form");
  const err = main.querySelector("#routine-editor-err");
  const resolveMsg = main.querySelector("#routine-resolve-result");
  const defaultRepo = plansResp?.default_repo_url || "";
  const defaultRef = plansResp?.default_ref || "mem2.0";
  let editing = null;
  let sutMode = "branch";

  function updateSelection() {
    const count = form.querySelectorAll('input[name="routine_target"]:checked').length;
    const preset = form.elements.sampling_preset.selectedOptions[0]?.textContent || "";
    form.querySelector("#routine-selection").textContent = `已选 ${count} 个目标 · ${preset}`;
  }
  form.addEventListener("change", updateSelection);

  function syncSutMode(next) {
    sutMode = next === "mr" ? "mr" : "branch";
    form.querySelectorAll("[data-sut-mode]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.sutMode === sutMode)));
    const repo = form.elements.sut_repo.value.trim().toLowerCase();
    main.querySelector("#routine-repo-wrap").hidden = sutMode === "mr" && (!repo || repo === defaultRepo.toLowerCase());
    main.querySelector("#routine-recent-chips").hidden = sutMode === "mr";
    main.querySelector("#routine-ref-label").textContent = sutMode === "mr" ? "PR 号或链接" : "分支 / Commit";
    form.elements.sut_ref.placeholder = sutMode === "mr" ? "如 PR#559、!559 或 PR 网页链接" : "如 mem2.0、feat/my-branch 或 commit SHA";
  }

  function openEditor(p) {
    if (!p) return;
    editing = p;
    err.textContent = "";
    resolveMsg.textContent = "";
    main.querySelector("#routine-editor-title").textContent = `${p.label} · ${manual ? "运行一次" : "编辑定时"}`;
    if (!manual) {
      main.querySelector("#routine-editor-days").textContent = p.weekday_label;
      form.elements.enabled.checked = Boolean(p.enabled);
      form.elements.trigger_at.value = p.trigger_at || "00:00";
    }
    const selected = new Set(p.targets || []);
    form.querySelectorAll('input[name="routine_target"]').forEach((box) => { box.checked = selected.has(box.value); });
    form.elements.sut_repo.value = p.sut_repo || defaultRepo;
    form.elements.sut_ref.value = p.sut_mode === "mr" ? p.sut_mr || p.sut_ref || "" : p.sut_ref || defaultRef;
    form.elements.deadline_at.value = p.deadline_at || "";
    form.elements.sampling_preset.innerHTML = (p.sampling_presets || []).map((x) => opt(x.id, x.label, p.sampling_preset)).join("");
    form.elements.update_kit.checked = p.update_kit !== false;
    form.elements.update_competitors.checked = p.update_competitors !== false;
    syncSutMode(p.sut_mode);
    updateSelection();
    form.hidden = false;
    if (manual) return;
    form.elements.enabled.focus({ preventScroll: true });
    form.scrollIntoView({ block: "nearest" });
  }

  function collect() {
    const targets = [...form.querySelectorAll('input[name="routine_target"]:checked')].map((x) => x.value);
    const ref = form.elements.sut_ref.value.trim();
    if (sutMode === "mr" && !ref) throw Error("PR 模式请填写 PR 号或链接");
    const repo = sutMode === "mr" && /^https?:\/\//i.test(ref) ? "" : form.elements.sut_repo.value.trim();
    return {
      ...(manual ? { routine_plan: editing.id } : {
        enabled: form.elements.enabled.checked,
        trigger_at: form.elements.trigger_at.value.trim(),
      }),
      deadline_at: form.elements.deadline_at.value.trim(),
      targets,
      sampling_preset: form.elements.sampling_preset.value,
      sut_mode: sutMode,
      sut_repo: repo,
      sut_ref: sutMode === "mr" ? "" : ref,
      sut_mr: sutMode === "mr" ? ref : "",
      update_kit: Boolean(form.elements.update_kit.checked),
      update_competitors: Boolean(form.elements.update_competitors.checked),
    };
  }

  form.querySelectorAll("[data-sut-mode]").forEach((b) => { b.onclick = () => syncSutMode(b.dataset.sutMode); });
  form.querySelectorAll("[data-recent-repo]").forEach((b) => {
    b.onclick = () => { form.elements.sut_repo.value = b.dataset.recentRepo || ""; form.elements.sut_ref.value = b.dataset.recentRef || ""; };
  });
  form.querySelectorAll("[data-target-preset]").forEach((b) => {
    b.onclick = () => {
      form.querySelectorAll('input[name="routine_target"]').forEach((box) => {
        const meta = availTargets.find((t) => t.id === box.value);
        if (b.dataset.targetPreset === "saved") box.checked = editing.targets.includes(box.value);
        else if (b.dataset.targetPreset === "agent") box.checked = meta?.subject_id === "agent_memory" && Boolean(meta?.enabled);
        else box.checked = box.value === "agent_memory__baseline_top50";
      });
      updateSelection();
    };
  });
  main.querySelector("#routine-resolve-btn").onclick = async (ev) => {
    const btnEl = ev.currentTarget;
    btnEl.disabled = true;
    resolveMsg.className = "sut-resolve-result";
    resolveMsg.textContent = "正在通过 git ls-remote 校验…";
    try {
      const ref = form.elements.sut_ref.value.trim();
      const repo = sutMode === "mr" && /^https?:\/\//i.test(ref) ? "" : form.elements.sut_repo.value.trim();
      const res = await api("/api/daily/resolve-ref", { repo_url: repo, ref });
      if (res.repo_url) form.elements.sut_repo.value = res.repo_url;
      resolveMsg.className = "sut-resolve-result ok";
      resolveMsg.innerHTML = `校验通过：<code>${escapeHTML(res.short_commit)}</code> · ${escapeHTML(res.repo_label)} @ <code>${escapeHTML(res.ref)}</code>`;
    } catch (e) {
      resolveMsg.className = "sut-resolve-result err";
      resolveMsg.textContent = `校验失败：${e.message}`;
    } finally {
      btnEl.disabled = false;
    }
  };
  const button = form.querySelector('button[type="submit"]');
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    if (!editing || form.hidden || button.hidden || button.disabled) return;
    err.textContent = "";
    button.disabled = true;
    try {
      const payload = collect();
      if (manual && !payload.targets.length) throw Error("请至少选择 1 个评测目标");
      await submit(editing, payload);
    } catch (e) {
      err.textContent = e.message;
    } finally {
      button.disabled = false;
    }
  };
  return openEditor;
}
