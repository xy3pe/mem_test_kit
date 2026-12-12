import assert from "node:assert/strict";
import test from "node:test";
import { renderRoutinePanel, routineToggleLabel } from "../../../../mem_eval_workbench/frontend/js/pages/tasks-routines.js";
import { launchModes, runStatusHtml, planBadges } from "../../../../mem_eval_workbench/frontend/js/components/routine-plans.js";
import { editorHtml } from "../../../../mem_eval_workbench/frontend/js/components/routine-editor.js";

const plansResp = {
  plans: [
    { id: "daily", label: "工作日日评", enabled: true, deadline_at: "08:00", targets: ["a", "b"] },
    { id: "weekly_locomo", label: "LoCoMo 周评", enabled: false, deadline_at: "", sut_ref: "<branch>", targets: ["b", "c"] },
  ],
  available_targets: [{ id: "c", profile_id: "custom" }],
};

test("disabled timers still have one-off launch links, separate from editing", () => {
  const html = renderRoutinePanel({ plansResp, availTargets: [], openInitially: true });
  assert.match(html, /href="#\/launch\?plan=weekly_locomo"/);
  assert.match(html, /运行一次/);
  assert.match(html, /编辑定时/);
  assert.doesNotMatch(html, /立即运行|仅运行本次/);
  assert.match(html, /截止 08:00/);
  assert.match(html, /不限时/);
  assert.match(html, /&lt;branch&gt;/);
  assert.match(routineToggleLabel(plansResp), /定时评测.*1 项已开启/);
});

test("busy runs allow preparation and progress inspection without queuing", () => {
  const liveStatus = { active: true, batch_id: "2026-12-12" };
  const html = renderRoutinePanel({ plansResp, availTargets: [], liveStatus });
  assert.match(html, /href="#\/launch\?plan=daily"/);
  assert.match(html, /data-routine-edit="weekly_locomo"/);
  assert.match(html, /href="#\/suite\/2026-12-12"/);
  assert.match(html, /不会自动排队/);
  assert.doesNotMatch(runStatusHtml({ active: false }), /查看进度/);
  assert.match(runStatusHtml(null), /重试/);
});

test("plan membership comes from target lists, independent of the old daily flag", () => {
  const both = planBadges({ id: "other", routine_target_id: "b" }, plansResp);
  assert.match(both, /日评/);
  assert.match(both, /周评.*已关闭/);
  assert.doesNotMatch(planBadges({ id: "custom", daily_routine: true }, plansResp), /日评/);
  assert.match(planBadges({ id: "custom" }, plansResp), /周评/);
  assert.equal(planBadges({ id: "none", daily_routine: true }, plansResp), "");
  assert.equal(planBadges({ id: "a" }, null), "");
});

test("launcher exposes all modes and never silently falls back to a different plan", () => {
  const nav = launchModes(plansResp, "weekly_locomo");
  assert.match(nav, /自定义评测.*工作日日评.*LoCoMo 周评/s);
  assert.match(nav, /plan=weekly_locomo" aria-current="page"/);
  assert.match(launchModes(null, ""), /加载失败/);
  const manual = editorHtml({ plansResp, availTargets: [], manual: true });
  assert.doesNotMatch(manual, /name="enabled"|name="trigger_at"|保存定时/);
  assert.match(manual, /name="deadline_at"/);
  assert.match(manual, /立即运行/);
});
