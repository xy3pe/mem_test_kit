// Routine plan panel for #/tasks: weekday daily + Saturday LoCoMo weekly cards, editor, run-now.
import { api } from "../core/api.js";
import { notify } from "../core/dom.js";
import { escapeHTML, opt, shortRepoLabel, time } from "../core/format.js";
import { state, triggerRoute } from "../core/state.js";

const STATUS_MAP = {
  started: "已启动",
  launching: "启动中",
  skipped_busy: "跳过（当时已有批次运行）",
  error: "触发失败",
};

function lastText(p) {
  if (!p.last_triggered_at) return "尚未定时触发";
  const status = STATUS_MAP[p.last_status] || p.last_status || "已记录";
  return `${time(p.last_triggered_at)} · ${status}${p.last_batch_id ? `（${p.last_batch_id}）` : ""}`;
}

function sutText(p, defaultRepo) {
  const repo = p.sut_repo && p.sut_repo !== defaultRepo ? shortRepoLabel(p.sut_repo) : "官方仓";
  const ref = p.sut_mode === "mr" ? `PR ${p.sut_mr || p.sut_ref}` : p.sut_ref || "mem2.0";
  return `${repo} @ ${ref}`;
}

function presetLabel(p) {
  return (p.sampling_presets || []).find((x) => x.id === p.sampling_preset)?.label || p.sampling_preset;
}

function planCard(p, { defaultRepo, busy }) {
  const deadline = p.deadline_at ? `截止 ${p.deadline_at}` : "不限时";
  return `<article class="routine-card" data-plan="${escapeHTML(p.id)}">
    <div class="routine-card-head">
      <strong>${escapeHTML(p.label)}</strong>
      <span class="routine-state"><i class="sched-dot${p.enabled ? " on" : ""}" aria-hidden="true"></i>${p.enabled ? "已开启" : "未开启"}</span>
    </div>
    <dl class="routine-card-meta">
      <dt>时间</dt><dd>${escapeHTML(`${p.weekday_label} ${p.trigger_at} · ${deadline}`)}</dd>
      <dt>题集</dt><dd>${escapeHTML(presetLabel(p))}</dd>
      <dt>目标</dt><dd>${(p.targets || []).length} 个</dd>
      <dt>代码</dt><dd>${escapeHTML(sutText(p, defaultRepo))}</dd>
      <dt>下次</dt><dd>${p.next_trigger_at ? escapeHTML(time(p.next_trigger_at)) : "未开启"}</dd>
      <dt>上次</dt><dd>${escapeHTML(lastText(p))}</dd>
    </dl>
    <div class="actions">
      <button type="button" data-routine-edit="${escapeHTML(p.id)}">编辑 / 补跑</button>
      <button type="button" class="primary" data-routine-run="${escapeHTML(p.id)}"${busy ? " disabled" : ""}>立即运行</button>
    </div>
  </article>`;
}

function editorHtml({ availTargets, recentSources, defaultRepo, defaultRef, busy }) {
  const targets = availTargets
    .map(
      (t) => `<label class="daily-target-item">
        <input type="checkbox" name="routine_target" value="${escapeHTML(t.id)}">
        <div><span>${escapeHTML(t.name || `${t.subject_name} · ${t.config_group}`)}${
          t.profile_id
            ? ` <a class="inline-edit-link" target="_blank" rel="noopener" href="#/profile-edit/${encodeURIComponent(t.profile_id)}">编辑方案 ↗</a>`
            : ""
        }</span><small>${escapeHTML(t.description || t.id)}</small></div>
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
    <div class="rowhead"><h3 id="routine-editor-title">编辑例行计划</h3></div>
    <div class="schedule-status-strip">
      <label><span class="memory-switch"><input type="checkbox" role="switch" name="enabled"><span aria-hidden="true"></span></span>
        启用定时（上海时间 · <span id="routine-editor-days"></span>）</label>
    </div>
    <div class="daily-trigger-grid">
      <div>
        <div class="rowhead daily-subhead">
          <strong>评测目标（来自配置管理）</strong>
          <div class="quick-chips">
            <a class="quick-chip" href="#/configs">管理例行配置 →</a>
            <button type="button" class="quick-chip" data-target-preset="enabled">恢复默认</button>
            <button type="button" class="quick-chip" data-target-preset="agent">仅 Agent Memory</button>
            <button type="button" class="quick-chip" data-target-preset="baseline">仅 baseline_top50</button>
          </div>
        </div>
        <div class="daily-target-list">${targets}</div>
      </div>
      <div>
        <div class="sut-source-head">
          <strong>Agent Memory 代码来源（覆盖本计划所有 Agent Memory 目标）</strong>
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
          <label>触发时间<input type="text" name="trigger_at" placeholder="00:00" required></label>
          <label>截止时间（留空不限时）<input type="text" name="deadline_at" placeholder="不限时"></label>
          <label>采样档位<select name="sampling_preset"></select></label>
        </div>
        <div class="schedule-update-checks">
          <label><input type="checkbox" name="update_kit">每次运行前更新 mem_test_kit</label>
          <label><input type="checkbox" name="update_competitors">更新竞品仓</label>
        </div>
      </div>
    </div>
    <div class="daily-trigger-foot">
      <span class="help">补跑时勾选目标，点击「仅运行本次」。本次修改不会保存到定时计划。周评不计入日评趋势。</span>
      <div class="actions">
        <span class="formerror" role="alert" id="routine-editor-err"></span>
        <button type="button" id="routine-editor-cancel">取消</button>
        <button type="button" id="routine-editor-run"${busy ? " disabled" : ""}>仅运行本次</button>
        <button type="submit" class="primary" id="routine-editor-save">保存计划</button>
      </div>
    </div>
  </form>`;
}

export function renderRoutinePanel({ plansResp, availTargets, liveStatus, openInitially }) {
  const plans = plansResp?.plans || [];
  const defaultRepo = plansResp?.default_repo_url || "https://gitcode.com/openJiuwen/agent-memory.git";
  const defaultRef = plansResp?.default_ref || "mem2.0";
  const busy = Boolean(liveStatus?.active);
  const busyNote = busy
    ? `<p class="routine-busy">批次 <code>${escapeHTML(liveStatus.batch_id || "")}</code> 正在运行；日评、周评、手动例行与对比实验共用一个运行槽位，结束后才能立即运行。</p>`
    : "";
  return `<section class="daily-trigger-panel" id="routine-panel"${openInitially ? "" : " hidden"}>
    <div class="rowhead"><h2>例行计划</h2><button type="button" id="routine-panel-close">收起</button></div>
    ${plansResp?.host_cron_detected ? '<p class="schedule-warn">检测到宿主机 crontab 仍有旧版每日例行任务，请移除以免与例行计划重复触发。</p>' : ""}
    ${plansResp ? "" : '<p class="schedule-warn">例行计划加载失败，请刷新重试。</p>'}
    ${busyNote}
    <div class="routine-cards">${plans.map((p) => planCard(p, { defaultRepo, busy })).join("")}</div>
    ${editorHtml({ availTargets, recentSources: plansResp?.recent_sources || [], defaultRepo, defaultRef, busy })}
  </section>`;
}

export function routineToggleLabel(plansResp) {
  const on = (plansResp?.plans || []).filter((p) => p.enabled);
  const text = !plansResp ? "加载失败" : on.length ? on.map((p) => p.label).join(" · ") : "未开启";
  return `<i class="sched-dot${on.length ? " on" : ""}" aria-hidden="true"></i>例行计划 · ${escapeHTML(text)}`;
}

export function wireRoutinePanel(main, { plansResp, availTargets }) {
  const panel = main.querySelector("#routine-panel");
  const form = main.querySelector("#routine-plan-form");
  const err = main.querySelector("#routine-editor-err");
  const resolveMsg = main.querySelector("#routine-resolve-result");
  const plans = new Map((plansResp?.plans || []).map((p) => [p.id, p]));
  const defaultRepo = plansResp?.default_repo_url || "https://gitcode.com/openJiuwen/agent-memory.git";
  const defaultRef = plansResp?.default_ref || "mem2.0";
  let editing = null;
  let sutMode = "branch";

  function syncSutMode(next) {
    sutMode = next === "mr" ? "mr" : "branch";
    form.querySelectorAll("[data-sut-mode]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.sutMode === sutMode)));
    const repo = form.elements.sut_repo.value.trim().toLowerCase();
    main.querySelector("#routine-repo-wrap").hidden = sutMode === "mr" && (!repo || repo === defaultRepo.toLowerCase());
    main.querySelector("#routine-recent-chips").hidden = sutMode === "mr";
    main.querySelector("#routine-ref-label").textContent = sutMode === "mr" ? "PR 号或链接" : "分支 / Commit";
    form.elements.sut_ref.placeholder = sutMode === "mr" ? "如 PR#559、!559 或 PR 网页链接" : "如 mem2.0、feat/my-branch 或 commit SHA";
  }

  function openEditor(planId) {
    const p = plans.get(planId);
    if (!p) return;
    editing = planId;
    err.textContent = "";
    resolveMsg.textContent = "";
    main.querySelector("#routine-editor-title").textContent = `编辑：${p.label}`;
    main.querySelector("#routine-editor-days").textContent = p.weekday_label;
    form.elements.enabled.checked = Boolean(p.enabled);
    const selected = new Set(p.targets || []);
    form.querySelectorAll('input[name="routine_target"]').forEach((box) => { box.checked = selected.has(box.value); });
    form.elements.sut_repo.value = p.sut_repo || defaultRepo;
    form.elements.sut_ref.value = p.sut_mode === "mr" ? p.sut_mr || p.sut_ref || "" : p.sut_ref || defaultRef;
    form.elements.trigger_at.value = p.trigger_at || "00:00";
    form.elements.deadline_at.value = p.deadline_at || "";
    form.elements.sampling_preset.innerHTML = (p.sampling_presets || []).map((x) => opt(x.id, x.label, p.sampling_preset)).join("");
    form.elements.update_kit.checked = p.update_kit !== false;
    form.elements.update_competitors.checked = p.update_competitors !== false;
    syncSutMode(p.sut_mode);
    form.hidden = false;
    form.elements.enabled.focus({ preventScroll: true });
    form.scrollIntoView({ block: "nearest" });
  }

  function collect() {
    const targets = [...form.querySelectorAll('input[name="routine_target"]:checked')].map((x) => x.value);
    const ref = form.elements.sut_ref.value.trim();
    if (sutMode === "mr" && !ref) throw Error("PR 模式请填写 PR 号或链接");
    const repo = sutMode === "mr" && /^https?:\/\//i.test(ref) ? "" : form.elements.sut_repo.value.trim();
    return {
      enabled: Boolean(form.elements.enabled.checked),
      trigger_at: form.elements.trigger_at.value.trim(),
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

  const toggle = main.querySelector("#routine-panel-toggle");
  function showPanel(visible) {
    panel.hidden = !visible;
    toggle.setAttribute("aria-expanded", String(visible));
  }
  toggle.onclick = () => showPanel(panel.hidden);
  main.querySelector("#routine-panel-close").onclick = () => {
    showPanel(false);
    toggle.focus();
    if (location.hash.includes("schedule=1") || location.hash.includes("trigger=1")) history.replaceState(null, "", "#/tasks");
  };
  main.querySelector("#routine-editor-cancel").onclick = () => { form.hidden = true; editing = null; };
  form.querySelectorAll("[data-sut-mode]").forEach((b) => { b.onclick = () => syncSutMode(b.dataset.sutMode); });
  form.querySelectorAll("[data-recent-repo]").forEach((b) => {
    b.onclick = () => { form.elements.sut_repo.value = b.dataset.recentRepo || ""; form.elements.sut_ref.value = b.dataset.recentRef || ""; };
  });
  form.querySelectorAll("[data-target-preset]").forEach((b) => {
    b.onclick = () => {
      form.querySelectorAll('input[name="routine_target"]').forEach((box) => {
        const meta = availTargets.find((t) => t.id === box.value);
        if (b.dataset.targetPreset === "enabled") box.checked = Boolean(meta?.enabled);
        else if (b.dataset.targetPreset === "agent") box.checked = meta?.subject_id === "agent_memory" && Boolean(meta?.enabled);
        else box.checked = box.value === "agent_memory__baseline_top50";
      });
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
  form.onsubmit = async (ev) => {
    ev.preventDefault();
    if (!editing) return;
    err.textContent = "";
    let payload;
    try { payload = collect(); } catch (e) { err.textContent = e.message; return; }
    const saveBtn = main.querySelector("#routine-editor-save");
    saveBtn.disabled = true;
    try {
      const saved = await api(`/api/routine-plans/${encodeURIComponent(editing)}`, payload);
      notify(saved.enabled ? `${saved.label}已保存，下次 ${time(saved.next_trigger_at)}` : `${saved.label}已保存（未开启定时）`);
      history.replaceState(null, "", "#/tasks?schedule=1");
      triggerRoute({ fresh: true, preserveScroll: window.scrollY });
    } catch (e) {
      err.textContent = e.message;
    } finally {
      saveBtn.disabled = false;
    }
  };
  async function runPlan(planId, changes) {
    const p = plans.get(planId);
    const controls = [...panel.querySelectorAll("button:not(:disabled)")];
    controls.forEach((button) => { button.disabled = true; });
    try {
      const started = changes
        ? await api("/api/daily/runs", { routine_plan: planId, ...changes })
        : await api(`/api/routine-plans/${encodeURIComponent(planId)}/run`, {});
      if (started?.batch_id) state.expandedSuites.add(started.batch_id);
      notify(`已启动「${p.label}」${changes ? "，定时计划保持不变" : ""}`);
      history.replaceState(null, "", "#/tasks");
      Object.assign(state.taskFilter, { kind: "all", page: 1, s: "", q: "" });
      triggerRoute({ fresh: true });
    } catch (e) {
      if (changes) err.textContent = e.message;
      else notify(`启动失败：${e.message}`);
      controls.forEach((button) => { button.disabled = false; });
    }
  }

  main.querySelector("#routine-editor-run").onclick = () => {
    err.textContent = "";
    try {
      const { enabled, trigger_at, ...changes } = collect();
      if (!changes.targets.length) throw Error("请至少选择 1 个评测目标");
      return runPlan(editing, changes);
    } catch (e) { err.textContent = e.message; }
  };
  panel.addEventListener("click", (ev) => {
    const editBtn = ev.target.closest("[data-routine-edit]");
    if (editBtn) { openEditor(editBtn.dataset.routineEdit); return; }
    const runBtn = ev.target.closest("[data-routine-run]");
    if (runBtn && !runBtn.disabled) runPlan(runBtn.dataset.routineRun);
  });
  return { panel };
}
