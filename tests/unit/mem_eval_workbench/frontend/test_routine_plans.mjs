import assert from "node:assert/strict";
import test from "node:test";
import { renderRoutinePanel, routineToggleLabel } from "../../../../mem_eval_workbench/frontend/js/pages/tasks-routines.js";

const plansResp = {
  plans: [
    { id: "daily", label: "工作日日评", enabled: true, deadline_at: "08:00" },
    { id: "weekly_locomo", label: "LoCoMo 周评", enabled: false, deadline_at: "", sut_ref: "<branch>" },
  ],
};

test("routine panel allows one-off launches even with the weekly timer off", () => {
  const html = renderRoutinePanel({ plansResp, availTargets: [], openInitially: true });
  assert.match(html, /data-routine-run="weekly_locomo">立即运行/);
  assert.match(html, /id="routine-editor-run">仅运行本次/);
  assert.match(html, /截止 08:00/);
  assert.match(html, /不限时/);
  assert.match(html, /&lt;branch&gt;/);
  assert.doesNotMatch(routineToggleLabel(plansResp), /周评/);
});

test("busy batches lock both launch paths but keep plan editing available", () => {
  const liveStatus = { active: true, batch_id: "2026-12-12" };
  const html = renderRoutinePanel({ plansResp, availTargets: [], liveStatus });
  assert.match(html, /data-routine-run="daily" disabled/);
  assert.match(html, /data-routine-run="weekly_locomo" disabled/);
  assert.match(html, /id="routine-editor-run" disabled/);
  assert.match(html, /data-routine-edit="weekly_locomo">/);
  assert.match(html, /2026-12-12/);
});
