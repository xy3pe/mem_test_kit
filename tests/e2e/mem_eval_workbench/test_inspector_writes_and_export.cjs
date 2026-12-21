const assert = require("node:assert/strict");
const test = require("node:test");
const {workbench, origin} = require("./workbench_fixture.cjs");

test("memory inspector links evidence snippets, writes tab, and export menu", async t => {
  const taskId = "c".repeat(32);
  const storeId = "d".repeat(64);
  const scope = {org: "eval:test:locomo", space: "", user: "conv-1", agent: "", session: ""};
  const {page} = await workbench(t, 1440, "tasks");

  await page.route("**/api/explorer", route => route.fulfill({json: {
    mcp: false,
    tasks: [{
      id: taskId, name: "Agent Memory · Write Trace E2E", created: "2026-12-21T02:00:00+00:00",
      started: "2026-12-21T02:00:00+00:00", status: "succeeded", daily_batch_id: "",
      trigger_source: "manual", cutoff: 50, planned: 2, completed: 2, commit: "abc12345",
      sut_ref: "mem2.0", backend_mode: "ephemeral-docker", ephemeral_backend_destroyed: true,
      has_report: true, score: 50.0,
    }],
  }}));
  await page.route(`**/api/explorer/${taskId}/questions*`, route => route.fulfill({json: {
    has_report: true, has_report_html: true, live: false, total: 2,
    stores: [{
      id: storeId, name: "conv-1", history_id: "conv-1", sample: 1, dataset: "locomo",
      dataset_label: "LoCoMo", has_allocation: true, scope, question_count: 2, failed_count: 1,
      unit_count: 2, report_indices: [1, 2], report_index_range: "#1–#2", failed_indices: [1],
    }],
    items: [
      {
        index: 1, query_id: "conv-1#q0001", history_id: "conv-1", store_id: storeId, sample: 1,
        has_snapshot: true, dataset: "locomo", dataset_label: "LoCoMo",
        question: "Where did Alice move?", passed: false, failed: true, score: 0.0,
        diagnosis_code: "missing_write", diagnosis_label: "未写入",
      },
      {
        index: 2, query_id: "conv-1#q0002", history_id: "conv-1", store_id: storeId, sample: 1,
        has_snapshot: true, dataset: "locomo", dataset_label: "LoCoMo",
        question: "What is her hobby?", passed: true, failed: false, score: 1.0,
        diagnosis_code: "passed", diagnosis_label: "通过",
      },
    ],
    datasets: [{dataset: "locomo", dataset_label: "LoCoMo", question_count: 2, failed_count: 1, store_count: 1, failed_store_count: 1}],
  }}));
  await page.route(`**/api/explorer/${taskId}/${storeId}/*`, async route => {
    const op = route.request().url().split("/").pop();
    if (op === "backends") return route.fulfill({json: {mode: "snapshot", redis: false, elasticsearch: false, milvus: false}});
    if (op === "questions") return route.fulfill({json: {
      has_report: true, history_id: "conv-1", unit_count: 2, snapshot_unit_count: 2, count: 2, failed_count: 1, total: 2,
      items: [{
        index: 1, query_id: "conv-1#q0001", history_id: "conv-1", dataset_name: "LoCoMo",
        question: "Where did Alice move?", reference_answers: ["Lisbon"], model_answer: "Unknown",
        passed: false, failed: true, score: 0.0,
        diagnosis: {code: "missing_write", label: "未写入", reason: "D1:3 rejected"},
        evidence_check: {
          gold_total: 2, persisted_hits: 1, retrieved_hits: 1,
          gold_items: [
            {
              kind: "event", event_id: "D1:1", session_id: "D1", timestamp: "2023-05-08T13:56:00+00:00",
              speaker: "user", text: "I moved to Lisbon", persisted_in_store: true, retrieved_in_top_k: true, retrieved_rank: 1,
              persisted_snippets: [
                {unit_id: "u-1", timestamp: "2023-05-08T13:56:00+00:00", content: "Alice relocated to Lisbon", exists_in_snapshot: true},
              ],
            },
            {
              kind: "event", event_id: "D1:3", session_id: "D1", timestamp: "2023-05-08T13:58:00+00:00",
              speaker: "user", text: "Studio is on Rua Augusta", persisted_in_store: false, retrieved_in_top_k: false,
              persisted_snippets: [],
            },
          ],
        },
        retrieved_contexts: [{rank: 1, unit_id: "u-1", score: 0.9, content: "Alice relocated to Lisbon", is_gold: true, exists_in_snapshot: true}],
      }],
    }});
    if (op === "list") return route.fulfill({json: {total: 2, count: 2, total_count: 2, offset: 0, limit: 20, items: [], tier_counts: {"": 2}}});
    if (op === "get") return route.fulfill({json: {id: "u-1", tier: "episodic", lifecycle: "active", scope, layers: {l0: "Alice relocated to Lisbon"}, segments: [{content: "Full Lisbon memory"}]}});
    if (op === "writes") {
      const body = JSON.parse(route.request().postData() || "{}");
      assert.deepEqual(body.gold_event_ids, ["D1:1", "D1:3"]);
      assert.deepEqual(body.gold_session_ids, []);
      const allItems = [
        {
          seq: 1, event_id: "D1:1", session_id: "D1", turn_id: "1", role: "user",
          timestamp: "2023-05-08T13:56:00+00:00", content: "I moved to Lisbon",
          status: "persisted", is_gold: true, rejection: null, unit_ids: ["u-1"],
          persisted_units: [{id: "u-1", tier: "episodic", lifecycle: "active", preview: "Alice relocated to Lisbon", temporal: {}, exists_in_snapshot: true}],
          observer_events: [{kind: "extractions", added: ["u-1"]}],
        },
        {
          seq: 2, event_id: "D1:3", session_id: "D1", turn_id: "3", role: "user",
          timestamp: "2023-05-08T13:58:00+00:00", content: "Studio is on Rua Augusta",
          status: "rejected", is_gold: true, rejection: {error_type: "ValidationError", reason: "empty_extract_payload"},
          unit_ids: [], persisted_units: [], observer_events: [{kind: "extractions", rejected: true}],
        },
      ];
      const q = String(body.query || "").toLowerCase();
      const filtered = allItems.filter(it => !q || `${it.event_id} ${it.content}`.toLowerCase().includes(q));
      return route.fulfill({json: {
        history_id: "conv-1", has_raw_history: true, add_infer: true,
        counts: {all: 2, persisted: 1, unmapped: 0, rejected: 1, gold: 2},
        count: filtered.length, total_count: 2, offset: 0, limit: 20, items: filtered,
      }});
    }
    return route.fallback();
  });

  await page.goto(origin + "/#/storage");
  await page.locator(".mi-gold-persisted").first().waitFor();

  // 1. Export dropdown menu shows sample & task URLs
  await page.locator("#mi-export-menu > summary").click();
  assert.equal(await page.locator("#mi-export-sample").getAttribute("href"), `/api/explorer/${taskId}/stores/${storeId}/export.json`);
  assert.equal(await page.locator("#mi-export-task").getAttribute("href"), `/api/explorer/${taskId}/export.json`);
  await page.locator("#mi-export-menu > summary").click();

  // 2. Evidence persisted snippet opens full unit detail with return breadcrumb
  assert.match(await page.locator(".mi-gold-persisted-body").textContent(), /Alice relocated to Lisbon/);
  await page.locator(".mi-gold-persisted .mi-mini-link").click();
  await page.locator(".mi-unit-crumb").waitFor();
  assert.match(await page.locator(".mi-unit-crumb").textContent(), /标准证据落库/);
  await page.locator(".mi-back-btn").click();
  await page.locator(".mi-gold-item.is-missing").waitFor();

  // 3. Missing evidence jumps straight into "写入明细" tab filtered to D1:3
  await page.locator(".mi-gold-item.is-missing button", {hasText: "去写入明细排查 →"}).click();
  await page.locator(".mi-write-card").first().waitFor();
  assert.equal(await page.locator("#mi-tab-writes").getAttribute("aria-selected"), "true");
  assert.match(await page.locator(".mi-diag-callout.is-fail").textContent(), /empty_extract_payload/);

  // 4. Clear search to see D1:1, select D1:1, click persisted unit card -> returns to write turn #1
  await page.locator("#mi-list-col button", {hasText: "清空"}).click();
  await page.locator(".mi-write-card", {hasText: "D1:1"}).click();
  await page.locator(".mi-write-unit-card").first().waitFor();
  await page.locator(".mi-write-unit-card").first().click();
  await page.locator(".mi-unit-crumb").waitFor();
  assert.match(await page.locator(".mi-unit-crumb").textContent(), /返回写入轮次 #1/);
  await page.locator(".mi-back-btn").click();
  await page.locator(".mi-write-unit-card").first().waitFor();

  // 5. Task detail page exposes "导出数据 JSON" button and report row link
  await page.route(`**/api/tasks/${taskId}`, route => route.fulfill({json: {
    id: taskId, status: "succeeded", has_report: true, planned: 2, completed: 2, score: 0.5,
    started: "2026-12-21T02:00:00+00:00", ended: "2026-12-21T02:05:00+00:00",
    config: {name: "Write Trace E2E", subject_id: "agent_memory", sample: "locomo", model: "qwen", cutoff: 50, engine: "default", cache: {}},
  }}));
  await page.goto(origin + `/#/task/${taskId}`);
  await page.locator("#export-task-json-btn").waitFor();
  assert.equal(await page.locator("#export-task-json-btn").getAttribute("href"), `/api/explorer/${taskId}/export.json`);
  assert.match(await page.locator("dl.meta").textContent(), /写入与查询数据 JSON/);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
});
