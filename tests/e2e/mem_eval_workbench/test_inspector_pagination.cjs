const assert = require("node:assert/strict");
const test = require("node:test");
const {workbench, origin} = require("./workbench_fixture.cjs");

test("memory inspector renders weekly batch and paginates all 50 recalled memories", async t => {
  const weeklyId = "b".repeat(32);
  const storeId = "a".repeat(64);
  const scope = {org: "eval:weekly:locomo", space: "", user: "conv-26", agent: "", session: ""};
  const ctxs = Array.from({length: 50}, (_, i) => ({
    rank: i + 1,
    unit_id: `u-${i + 1}`,
    score: Number((0.95 - i * 0.01).toFixed(3)),
    timestamp: "2023-05-25T10:00:00+00:00",
    speaker: "Alice",
    content: `Recalled memory item #${i + 1}`,
    is_gold: i + 1 === 23,
    exists_in_snapshot: true,
  }));
  const {page} = await workbench(t, 1440, "tasks");
  await page.route("**/api/explorer", route => route.fulfill({json: {
    mcp: false,
    tasks: [{
      id: weeklyId, name: "Agent Memory · baseline_top50", created: "2026-12-21T01:29:21+00:00",
      started: "2026-12-21T01:29:21+00:00", status: "succeeded", daily_batch_id: "2026-12-21_09-29-21",
      trigger_source: "routine", routine_plan: "weekly_locomo", trigger: "manual",
      cutoff: 50, planned: 1382, completed: 1382, commit: "de03b12ed6eb", sut_ref: "mem2.0",
      backend_mode: "ephemeral-docker", ephemeral_backend_destroyed: true, has_report: true,
      report_url: "/daily-reports/2026-12-21_09-29-21/agent_memory__baseline_top50/daily_eval_report.html",
      score: 93.56,
    }],
  }}));
  await page.route(`**/api/explorer/${weeklyId}/questions*`, route => route.fulfill({json: {
    has_report: true, has_report_html: true, live: false, total: 1,
    stores: [{id: storeId, name: "conv-26", history_id: "conv-26", sample: 1, dataset: "locomo_refined",
      dataset_label: "LoCoMo Refined", has_allocation: true, scope, question_count: 1, failed_count: 0,
      unit_count: 50, report_indices: [1], report_index_range: "#1", failed_indices: []}],
    items: [{index: 1, query_id: "conv-26#q0001", history_id: "conv-26", store_id: storeId, sample: 1,
      has_snapshot: true, dataset: "locomo_refined", dataset_label: "LoCoMo Refined",
      question: "Where did Alice go?", passed: true, failed: false, score: 1.0, diagnosis_code: "passed", diagnosis_label: "通过"}],
    datasets: [{dataset: "locomo_refined", dataset_label: "LoCoMo Refined", question_count: 1, failed_count: 0, store_count: 1, failed_store_count: 0}],
  }}));
  await page.route(`**/api/explorer/${weeklyId}/${storeId}/*`, route => {
    const op = route.request().url().split("/").pop();
    if (op === "backends") return route.fulfill({json: {mode: "snapshot", redis: false, elasticsearch: false, milvus: false}});
    if (op === "questions") return route.fulfill({json: {
      has_report: true, history_id: "conv-26", unit_count: 50, snapshot_unit_count: 50, count: 1, failed_count: 0, total: 1,
      items: [{index: 1, query_id: "conv-26#q0001", history_id: "conv-26", dataset_name: "LoCoMo Refined",
        question: "Where did Alice go?", reference_answers: ["Paris"], model_answer: "Paris",
        passed: true, failed: false, score: 1.0, retrieved_contexts: ctxs}],
    }});
    if (op === "list") return route.fulfill({json: {total: 50, count: 50, total_count: 50, offset: 0, limit: 20, items: [], tier_counts: {"": 50}}});
    if (op === "get") return route.fulfill({json: {id: "u-23", tier: "episodic", lifecycle: "active", scope, layers: {l0: "Gold memory #23"}, segments: [{content: "Full content #23"}]}});
    return route.fallback();
  });
  await page.goto(origin + "/#/storage");
  await page.locator(".mi-ret-list .mi-ret-item").first().waitFor();
  assert.match(await page.locator("#mi-task-trigger").textContent(), /周例行/);
  assert.match(await page.locator(".mi-ret-head-left h3").textContent(), /共 50 条/);
  assert.equal(await page.locator(".mi-ret-list .mi-ret-item").count(), 10);
  assert.equal(await page.locator(".mi-ret-pages .mi-page-btn.is-num").count(), 5);
  assert.match(await page.locator(".mi-ret-pager-info").textContent(), /第 1–10 条 \/ 共 50 条/);
  assert.equal(await page.locator("#mi-report-link").getAttribute("href"), "/daily-reports/2026-12-21_09-29-21/agent_memory__baseline_top50/daily_eval_report.html");
  // Jump directly to gold item #23 on page 3.
  await page.locator(".mi-gold-jump").first().click();
  assert.match(await page.locator(".mi-ret-pager-info").textContent(), /第 21–30 条 \/ 共 50 条/);
  assert.match(await page.locator(".mi-ret-list").textContent(), /Recalled memory item #23/);
  // Switch to page 5 and page sizes 20 / 50.
  await page.locator(".mi-ret-pages .mi-page-btn.is-num", {hasText: "5"}).click();
  assert.match(await page.locator(".mi-ret-pager-info").textContent(), /第 41–50 条 \/ 共 50 条/);
  await page.locator(".mi-ret-size-sel").selectOption("20");
  assert.equal(await page.locator(".mi-ret-list .mi-ret-item").count(), 10);
  await page.locator(".mi-ret-size-sel").selectOption("50");
  assert.equal(await page.locator(".mi-ret-list .mi-ret-item").count(), 50);
  // Open #23 unit detail and verify quick-switch strip centers on #23 (not capped at #12).
  await page.locator(".mi-ret-item.is-gold").click();
  await page.locator(".mi-unit-crumb").waitFor();
  assert.match(await page.locator(".mi-rank-strip").textContent(), /23\/50/);
  assert.match(await page.locator(".mi-rank-strip").textContent(), /#23 ★/);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
});
