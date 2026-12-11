// Daily schedule panel markup and interaction controller for #/tasks.
import { api } from "../core/api.js";
import { notify } from "../core/dom.js";
import { escapeHTML, opt, time } from "../core/format.js";
import { state, triggerRoute } from "../core/state.js";

const SCHED_STATUS_MAP = {
  started: "已启动",
  launching: "启动中",
  skipped_busy: "跳过（当时已有任务运行）",
  error: "触发失败",
};

export function renderSchedulePanel({
  sched, availTargets, samplingPresets, recentSources,
  defaultRepo, defaultRef, defaultDeadline, liveStatus, openInitially,
}) {
  const schedLastText = sched.last_triggered_at
    ? `${time(sched.last_triggered_at)} · ${SCHED_STATUS_MAP[sched.last_status] || sched.last_status || "已记录"}${sched.last_batch_id ? `（${sched.last_batch_id}）` : ""}`
    : "尚未触发过";
  const schedSelectedSet = new Set(sched.targets || []);

  return `<section class="daily-trigger-panel" id="daily-schedule-panel"${openInitially ? "" : " hidden"}>
    <div class="rowhead">
      <h2>例行评测调度</h2>
      <button type="button" id="daily-schedule-close">收起</button>
    </div>
    ${sched.host_cron_detected ? '<p class="schedule-warn">检测到宿主机系统 crontab 仍存在旧版每日例行任务。启用网站定时调度后，请移除宿主机 crontab 以免重复触发。</p>' : ""}
    <form id="daily-schedule-form">
      <div class="schedule-status-strip">
        <label>
          <span class="memory-switch"><input type="checkbox" role="switch" name="sched_enabled"${sched.enabled ? " checked" : ""}><span aria-hidden="true"></span></span>
          启用工作日日评和周六 LoCoMo 周评（上海时间）
        </label>
        <div class="schedule-meta">
          <span>下次日评 <strong id="sched-next-text">${sched.next_trigger_at ? escapeHTML(time(sched.next_trigger_at)) : "未开启"}</strong></span>
          <span>周六 00:00 · LoCoMo Refined 全量（1,382 题）</span>
          <span>下次周评 <strong id="sched-weekly-next">${sched.weekly?.next_trigger_at ? escapeHTML(time(sched.weekly.next_trigger_at)) : "未开启"}</strong></span>
          <span>上次周评 <strong>${sched.weekly?.last_triggered_at ? escapeHTML(time(sched.weekly.last_triggered_at) + " · " + (SCHED_STATUS_MAP[sched.weekly.last_status] || "已记录")) : "尚未触发过"}</strong></span>
          <span>上次日评 <strong id="sched-last-text">${escapeHTML(schedLastText)}</strong></span>
        </div>
      </div>
      <div class="daily-trigger-grid">
        <div>
          <div class="rowhead daily-subhead">
            <strong>例行评测目标（来自配置管理）</strong>
            <div class="quick-chips">
              <a class="quick-chip" href="#/configs">管理例行配置 →</a>
              <button type="button" class="quick-chip" data-sched-preset="enabled">恢复默认</button>
              <button type="button" class="quick-chip" data-sched-preset="agent">仅 Agent Memory</button>
              <button type="button" class="quick-chip" data-sched-preset="baseline">仅 baseline_top50</button>
            </div>
          </div>
          <div class="daily-target-list">
            ${availTargets
              .map(
                (t) => `<label class="daily-target-item">
                  <input type="checkbox" name="sched_target" value="${escapeHTML(t.id)}"${schedSelectedSet.has(t.id) ? " checked" : ""}>
                  <div><span>${escapeHTML(t.name || `${t.subject_name} · ${t.config_group}`)}${
                    t.profile_id
                      ? ` <a class="inline-edit-link" target="_blank" rel="noopener" href="#/profile-edit/${encodeURIComponent(t.profile_id)}">编辑方案 ↗</a>`
                      : ""
                  }</span><small>${escapeHTML(t.description || t.id)}</small></div>
                </label>`,
              )
              .join("")}
          </div>
        </div>
        <div>
          <div class="sut-source-head">
            <strong>Agent Memory 代码来源（定时批次统一覆盖所有 Agent Memory 例行目标）</strong>
            <div class="sut-mode-tabs" role="group" aria-label="定时代码来源模式">
              <button type="button" data-sched-sut-mode="branch" aria-pressed="${sched.sut_mode !== "mr"}">官方 / Fork 分支</button>
              <button type="button" data-sched-sut-mode="mr" aria-pressed="${sched.sut_mode === "mr"}">PR 号 / 链接</button>
            </div>
          </div>
          <div id="sched-remote-fields">
            <div class="quick-chips" id="sched-recent-chips">
              <button type="button" class="quick-chip" data-sched-recent-repo="${escapeHTML(defaultRepo)}" data-sched-recent-ref="${escapeHTML(defaultRef)}">官方 mem2.0</button>
              ${recentSources
                .map(
                  (s) =>
                    `<button type="button" class="quick-chip" data-sched-recent-repo="${escapeHTML(s.repo_url)}" data-sched-recent-ref="${escapeHTML(s.ref)}">${escapeHTML(s.repo_label)}${s.ref ? ` @ ${escapeHTML(s.ref)}` : ""}</button>`,
                )
                .join("")}
            </div>
            <div class="daily-remote-stack">
              <label id="sched-repo-wrap">代码仓库 URL
                <input type="text" name="sched_sut_repo" value="${escapeHTML(sched.sut_repo || defaultRepo)}" placeholder="${escapeHTML(defaultRepo)}">
              </label>
              <div class="sched-ref-row">
                <label><span id="sched-ref-label">分支 / Commit</span>
                  <input type="text" name="sched_sut_ref" value="${escapeHTML(sched.sut_ref || defaultRef)}" placeholder="如 mem2.0、feat/my-branch 或 !559">
                </label>
                <button type="button" id="sched-resolve-btn">校验分支</button>
              </div>
              <p class="sut-resolve-result" id="sched-resolve-result" aria-live="polite"></p>
            </div>
          </div>
          <div class="daily-schedule-times">
            <label>周一至周五日评时间
              <input type="text" name="sched_trigger_at" value="${escapeHTML(sched.trigger_at || "00:00")}" placeholder="00:00" required>
            </label>
            <label>日评截止时间（留空不限时）
              <input type="text" name="sched_deadline_at" value="${escapeHTML(sched.deadline_at ?? defaultDeadline)}" placeholder="08:00">
            </label>
            <label>日评采样档位
              <select name="sched_sampling_preset">
                ${samplingPresets.map((p) => opt(p.id, p.label, sched.sampling_preset || "daily_1152")).join("")}
              </select>
            </label>
          </div>
          <div class="schedule-update-checks">
            <label><input type="checkbox" name="sched_update_kit"${sched.update_kit !== false ? " checked" : ""}>每次运行前更新 mem_test_kit</label>
            <label><input type="checkbox" name="sched_update_competitors"${sched.update_competitors !== false ? " checked" : ""}>更新竞品仓</label>
          </div>
        </div>
      </div>
      <div class="daily-trigger-foot">
        <span class="help">仅官方 mem2.0 + 正式日评题池的结果会纳入「日评趋势」主曲线；自定义分支或 8 题冒烟仅记录在本页，不影响主趋势。</span>
        <div class="actions">
          <span class="formerror" id="daily-schedule-err"></span>
          <button type="button" id="daily-schedule-run-now"${liveStatus?.active ? " disabled" : ""}>立即运行日评</button>
          <button type="submit" class="primary" id="daily-schedule-save">保存定时配置</button>
        </div>
      </div>
    </form>
  </section>`;
}

export function wireSchedulePanel(main, { sched, availTargets, defaultRepo, defaultRef }) {
  const schedToggle = main.querySelector("#daily-schedule-toggle");
  const schedPanel = main.querySelector("#daily-schedule-panel");
  const schedClose = main.querySelector("#daily-schedule-close");
  const schedForm = main.querySelector("#daily-schedule-form");
  const schedErr = main.querySelector("#daily-schedule-err");
  const schedSaveBtn = main.querySelector("#daily-schedule-save");
  const schedRunNowBtn = main.querySelector("#daily-schedule-run-now");
  const schedRepoWrap = main.querySelector("#sched-repo-wrap");
  const schedRecentChips = main.querySelector("#sched-recent-chips");
  const schedRefLabel = main.querySelector("#sched-ref-label");
  const schedResolveBtn = main.querySelector("#sched-resolve-btn");
  const schedResolveMsg = main.querySelector("#sched-resolve-result");

  let schedSutMode = sched.sut_mode === "mr" ? "mr" : "branch";
  function syncSchedSutMode(next) {
    schedSutMode = next === "mr" ? "mr" : "branch";
    schedForm.querySelectorAll("[data-sched-sut-mode]").forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.schedSutMode === schedSutMode)),
    );
    const mrHasCustomRepo =
      schedSutMode === "mr" &&
      Boolean(schedForm.elements.sched_sut_repo.value.trim()) &&
      schedForm.elements.sched_sut_repo.value.trim().toLowerCase() !== defaultRepo.toLowerCase();
    schedRepoWrap.hidden = schedSutMode === "mr" && !mrHasCustomRepo;
    schedRecentChips.hidden = schedSutMode === "mr";
    if (schedSutMode === "mr") {
      schedRefLabel.textContent = "PR 号或链接";
      schedForm.elements.sched_sut_ref.placeholder = "如 PR#559、!559 或直接粘贴 PR 网页链接";
      if (schedForm.elements.sched_sut_ref.value === defaultRef) schedForm.elements.sched_sut_ref.value = "";
      if (schedResolveBtn) schedResolveBtn.textContent = "校验 PR";
    } else {
      schedRefLabel.textContent = "分支 / Commit";
      schedForm.elements.sched_sut_ref.placeholder = "如 mem2.0、feat/my-branch 或 commit SHA";
      if (!schedForm.elements.sched_sut_repo.value) schedForm.elements.sched_sut_repo.value = defaultRepo;
      if (!schedForm.elements.sched_sut_ref.value) schedForm.elements.sched_sut_ref.value = defaultRef;
      if (schedResolveBtn) schedResolveBtn.textContent = "校验分支";
    }
  }

  schedForm.querySelectorAll("[data-sched-sut-mode]").forEach((b) => {
    b.onclick = () => syncSchedSutMode(b.dataset.schedSutMode);
  });
  syncSchedSutMode(schedSutMode);

  if (schedResolveBtn) {
    schedResolveBtn.onclick = async () => {
      schedResolveBtn.disabled = true;
      schedResolveMsg.className = "sut-resolve-result";
      schedResolveMsg.textContent = "正在通过 git ls-remote 校验…";
      try {
        const refText = schedForm.elements.sched_sut_ref.value.trim();
        const repoText =
          schedSutMode === "mr" && /^https?:\/\//i.test(refText)
            ? ""
            : schedForm.elements.sched_sut_repo.value.trim();
        const res = await api("/api/daily/resolve-ref", { repo_url: repoText, ref: refText });
        if (res.repo_url) schedForm.elements.sched_sut_repo.value = res.repo_url;
        if (res.ref) schedForm.elements.sched_sut_ref.value = res.ref;
        if (schedSutMode === "mr" && res.repo_url && res.repo_url.toLowerCase() !== defaultRepo.toLowerCase()) {
          syncSchedSutMode("mr");
        }
        if (res.is_official_main && res.commit && state.settings) state.settings.revision = res.commit;
        schedResolveMsg.className = "sut-resolve-result ok";
        schedResolveMsg.innerHTML = `校验通过：<code>${escapeHTML(res.short_commit)}</code> · ${escapeHTML(res.repo_label)} @ <code>${escapeHTML(res.ref)}</code>`;
      } catch (err) {
        schedResolveMsg.className = "sut-resolve-result err";
        schedResolveMsg.textContent = `校验失败：${err.message}`;
      } finally {
        schedResolveBtn.disabled = false;
      }
    };
  }

  schedToggle.onclick = () => { schedPanel.hidden = !schedPanel.hidden; };
  schedClose.onclick = () => {
    schedPanel.hidden = true;
    if (location.hash.includes("schedule=1")) history.replaceState(null, "", "#/tasks");
  };
  schedForm.querySelectorAll("[data-sched-preset]").forEach((b) => {
    b.onclick = () => {
      const mode = b.dataset.schedPreset;
      schedForm.querySelectorAll('input[name="sched_target"]').forEach((box) => {
        const meta = availTargets.find((t) => t.id === box.value);
        if (mode === "enabled") box.checked = Boolean(meta?.enabled);
        else if (mode === "agent") box.checked = meta?.subject_type === "agent_memory" && Boolean(meta?.enabled);
        else if (mode === "baseline") box.checked = box.value === "agent_memory__baseline_top50";
      });
    };
  });
  schedForm.querySelectorAll("[data-sched-recent-repo]").forEach((b) => {
    b.onclick = () => {
      schedForm.elements.sched_sut_repo.value = b.dataset.schedRecentRepo || "";
      schedForm.elements.sched_sut_ref.value = b.dataset.schedRecentRef || "";
    };
  });

  function collectSchedPayload() {
    const targets = [...schedForm.querySelectorAll('input[name="sched_target"]:checked')].map((x) => x.value);
    if (!targets.length) throw Error("请至少选择一个每日例行目标");
    let sutRepo = "";
    let sutRef = "";
    if (schedSutMode === "mr") {
      sutRef = schedForm.elements.sched_sut_ref.value.trim();
      if (!sutRef) throw Error("PR 模式请填写 PR 号或链接");
      sutRepo = /^https?:\/\//i.test(sutRef) ? "" : schedForm.elements.sched_sut_repo.value.trim();
    } else {
      sutRepo = schedForm.elements.sched_sut_repo.value.trim();
      sutRef = schedForm.elements.sched_sut_ref.value.trim();
    }
    return {
      enabled: Boolean(schedForm.elements.sched_enabled.checked),
      trigger_at: schedForm.elements.sched_trigger_at.value.trim(),
      deadline_at: schedForm.elements.sched_deadline_at.value.trim(),
      targets,
      sampling_preset: schedForm.elements.sched_sampling_preset.value,
      sut_mode: schedSutMode,
      sut_repo: sutRepo,
      sut_ref: sutRef,
      update_kit: Boolean(schedForm.elements.sched_update_kit.checked),
      update_sut: false,
      update_competitors: Boolean(schedForm.elements.sched_update_competitors.checked),
    };
  }

  schedForm.onsubmit = async (ev) => {
    ev.preventDefault();
    schedErr.textContent = "";
    let payload;
    try { payload = collectSchedPayload(); } catch (err) { schedErr.textContent = err.message; return; }
    schedSaveBtn.disabled = true;
    try {
      const saved = await api("/api/daily/schedule", payload);
      main.querySelector("#sched-next-text").textContent = saved.next_trigger_at ? time(saved.next_trigger_at) : "未开启";
      main.querySelector("#sched-weekly-next").textContent = saved.weekly?.next_trigger_at ? time(saved.weekly.next_trigger_at) : "未开启";
      schedToggle.innerHTML = saved.enabled
        ? `<i class="sched-dot on" aria-hidden="true"></i>例行调度 · ${escapeHTML(saved.trigger_at || "00:00")}`
        : `<i class="sched-dot" aria-hidden="true"></i>例行调度 · 未开启`;
      notify(saved.enabled ? `例行调度已开启（工作日 ${saved.trigger_at} 日评，周六 00:00 周评）` : "例行调度已暂停");
    } catch (err) {
      schedErr.textContent = err.message;
    } finally {
      schedSaveBtn.disabled = false;
    }
  };

  schedRunNowBtn.onclick = async () => {
    schedErr.textContent = "";
    let payload;
    try { payload = collectSchedPayload(); } catch (err) { schedErr.textContent = err.message; return; }
    schedRunNowBtn.disabled = true;
    try {
      const started = await api("/api/daily/runs", {
        targets: payload.targets,
        sut_repo: payload.sut_repo,
        sut_ref: payload.sut_ref,
        sampling_preset: payload.sampling_preset,
        deadline_at: payload.deadline_at,
        update_kit: payload.update_kit,
        update_sut: false,
        update_competitors: payload.update_competitors,
      });
      if (started?.batch_id) state.expandedSuites.add(started.batch_id);
      schedPanel.hidden = true;
      if (location.hash.includes("schedule=1")) history.replaceState(null, "", "#/tasks");
      notify("已按定时配置立即启动例行评测");
      triggerRoute();
    } catch (err) {
      schedErr.textContent = err.message;
      schedRunNowBtn.disabled = false;
    }
  };

  return { schedPanel };
}
