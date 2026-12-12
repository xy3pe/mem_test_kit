// Routine plan panel for #/tasks: weekday daily + Saturday LoCoMo weekly cards, editor, run-now.
import { api } from "../core/api.js";
import { notify } from "../core/dom.js";
import { escapeHTML, shortRepoLabel, time } from "../core/format.js";
import { triggerRoute } from "../core/state.js";
import { bindEditor, editorHtml } from "../components/routine-editor.js";
import { runStatusHtml } from "../components/routine-plans.js";

const STATUS_MAP = {
  started: "已启动",
  launching: "启动中",
  skipped_busy: "跳过（当时已有批次运行）",
  error: "触发失败",
};

function lastTrigger(p) {
  if (!p.last_triggered_at) return "尚未定时触发";
  const status = STATUS_MAP[p.last_status] || p.last_status || "已记录";
  const text = escapeHTML(`${time(p.last_triggered_at)} · ${status}`);
  return p.last_batch_id ? `<a href="#/suite/${encodeURIComponent(p.last_batch_id)}">${text}</a>` : text;
}

function sutText(p, defaultRepo) {
  const repo = p.sut_repo && p.sut_repo !== defaultRepo ? shortRepoLabel(p.sut_repo) : "官方仓";
  const ref = p.sut_mode === "mr" ? `PR ${p.sut_mr || p.sut_ref}` : p.sut_ref || "mem2.0";
  return `${repo} @ ${ref}`;
}

function presetLabel(p) {
  return (p.sampling_presets || []).find((x) => x.id === p.sampling_preset)?.label || p.sampling_preset;
}

function planCard(p, defaultRepo) {
  const deadline = p.deadline_at ? `截止 ${p.deadline_at}` : "不限时";
  return `<article class="routine-card" data-plan="${escapeHTML(p.id)}">
    <div class="routine-card-head">
      <strong>${escapeHTML(p.label)}</strong>
      <span class="routine-state"><i class="sched-dot${p.enabled ? " on" : ""}" aria-hidden="true"></i>${p.enabled ? "已开启" : "未开启"}</span>
    </div>
    <p class="routine-timing">${escapeHTML(`${p.weekday_label} ${p.trigger_at} · ${deadline}`)}</p>
    <dl class="routine-card-meta">
      <dt>题集</dt><dd>${escapeHTML(presetLabel(p))} · ${(p.targets || []).length} 个目标</dd>
      <dt>代码</dt><dd>${escapeHTML(sutText(p, defaultRepo))}</dd>
      <dt>下次触发</dt><dd>${p.next_trigger_at ? escapeHTML(time(p.next_trigger_at)) : "未开启"}</dd>
      <dt>上次触发</dt><dd>${lastTrigger(p)}</dd>
    </dl>
    <div class="actions">
      <button type="button" data-routine-edit="${escapeHTML(p.id)}">编辑定时</button>
      <a class="btn primary" href="#/launch?plan=${encodeURIComponent(p.id)}" aria-label="运行一次${escapeHTML(p.label)}">运行一次</a>
    </div>
  </article>`;
}

export function renderRoutinePanel({ plansResp, availTargets, liveStatus, openInitially }) {
  const cards = (plansResp?.plans || []).map((p) => planCard(p, plansResp.default_repo_url)).join("");
  return `<section class="daily-trigger-panel" id="routine-panel"${openInitially ? "" : " hidden"}>
    <div class="rowhead"><h2>定时评测 <small>上海时间</small></h2><button type="button" id="routine-panel-close">收起</button></div>
    ${plansResp?.host_cron_detected ? '<p class="schedule-warn">宿主机仍有旧版 cron 任务，请检查是否重复触发。</p>' : ""}
    ${plansResp ? "" : '<p class="schedule-warn">定时评测加载失败，请刷新重试。</p>'}
    <div id="routine-status" role="status">${runStatusHtml(liveStatus)}</div>
    <div class="routine-cards">${cards}</div>
    ${editorHtml({ plansResp, availTargets })}
  </section>`;
}

export function routineToggleLabel(plansResp) {
  const count = (plansResp?.plans || []).filter((p) => p.enabled).length;
  const text = !plansResp ? "加载失败" : count ? `${count} 项已开启` : "未开启";
  return `<i class="sched-dot${count ? " on" : ""}" aria-hidden="true"></i>定时评测 · ${text}`;
}

export function wireRoutinePanel(main, { plansResp, availTargets, onToggle }) {
  const panel = main.querySelector("#routine-panel");
  const toggle = main.querySelector("#routine-panel-toggle");
  const form = main.querySelector("#routine-plan-form");
  function showPanel(visible) {
    panel.hidden = !visible;
    toggle.setAttribute("aria-expanded", String(visible));
    history.replaceState(null, "", visible ? "#/tasks?schedule=1" : "#/tasks");
    onToggle(visible);
  }
  toggle.onclick = () => showPanel(panel.hidden);
  main.querySelector("#routine-panel-close").onclick = () => {
    showPanel(false);
    toggle.focus();
  };
  const openEditor = bindEditor(main, {
    plansResp, availTargets,
    async submit(plan, payload) {
      const saved = await api(`/api/routine-plans/${encodeURIComponent(plan.id)}`, payload);
      notify(saved.enabled ? `${saved.label}已保存，下次 ${time(saved.next_trigger_at)}` : `${saved.label}已保存（未开启定时）`);
      if (panel.isConnected) triggerRoute({ fresh: true, preserveScroll: window.scrollY });
    },
  });
  let opener;
  panel.querySelectorAll("[data-routine-edit]").forEach((button) => {
    button.onclick = () => {
      opener = button;
      openEditor(plansResp.plans.find((p) => p.id === button.dataset.routineEdit));
    };
  });
  main.querySelector("#routine-editor-cancel").onclick = () => {
    form.hidden = true;
    opener?.focus();
  };
  return { panel };
}
