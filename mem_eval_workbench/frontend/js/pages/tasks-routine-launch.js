// Review a one-off daily or weekly run without changing the saved schedule.
import { api } from "../core/api.js";
import { header, notify } from "../core/dom.js";
import { getMain, scheduleVisiblePoll, state, triggerRoute } from "../core/state.js";
import { bindEditor, editorHtml } from "../components/routine-editor.js";
import { fetchActive, fetchPlans, launchModes, updateRunStatus } from "../components/routine-plans.js";

export async function showRoutineLaunch(gen, planId, defaultsP) {
  const [plansResp] = await Promise.all([fetchPlans(), defaultsP]);
  if (gen !== state.generation) return;
  const main = getMain();
  const plan = plansResp?.plans?.find((p) => p.id === planId);
  const availTargets = plansResp?.available_targets || [];
  main.innerHTML = header(
    "发起评测", "修改仅本次生效，不影响定时计划。",
    '<a class="btn" href="#/tasks?schedule=1">管理定时评测</a>', "发起评测",
  ) + launchModes(plansResp, planId);
  if (!plan) {
    if (plansResp) main.insertAdjacentHTML("beforeend", '<p role="alert">找不到这项定时评测，请重新选择。</p>');
    return;
  }
  main.insertAdjacentHTML("beforeend", `<section class="daily-trigger-panel routine-launch">
    <div id="routine-status" role="status">正在检查批次状态…</div>
    ${editorHtml({ plansResp, availTargets, manual: true })}
  </section>`);

  let revision = 0;
  async function refresh() {
    const request = ++revision;
    const status = await fetchActive().catch(() => null);
    if (request !== revision || gen !== state.generation) return;
    updateRunStatus(main, status, true);
    scheduleVisiblePoll(refresh, 5000);
  }

  const openEditor = bindEditor(main, {
    plansResp, availTargets, manual: true,
    async submit(selected, payload) {
      let started;
      try {
        started = await api("/api/daily/runs", payload);
      } catch (error) {
        if (gen === state.generation) await refresh();
        throw error;
      }
      if (gen !== state.generation) return;
      if (started?.batch_id) state.expandedSuites.add(started.batch_id);
      notify(`已启动「${selected.label}」，定时设置保持不变`);
      history.replaceState(null, "", "#/tasks");
      Object.assign(state.taskFilter, { kind: "all", page: 1, s: "", q: "" });
      triggerRoute({ fresh: true });
    },
  });
  openEditor(plan);
  refresh();
}
