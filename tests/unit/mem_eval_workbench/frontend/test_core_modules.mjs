import assert from "node:assert/strict";
import test from "node:test";
import {
  extractErrorMessage,
} from "../../../../mem_eval_workbench/frontend/js/core/api.js";
import {
  extractErrorMessage as extractExplorerErrorMessage,
} from "../../../../mem_eval_workbench/frontend/explorer/js/api.js";
import {
  hydrateDefaultsFromSession,
  invalidateViewCache,
  peekTaskCache,
  persistDefaultsToSession,
  readViewCache,
  SESSION_CACHE_PREFIX,
  shouldPersistCacheKey,
  viewCache,
  warmViewCache,
  writeViewCache,
} from "../../../../mem_eval_workbench/frontend/js/core/cache.js";
import {
  badge,
  buildUnifiedDiffUrl,
  escapeHTML,
  header,
  opt,
} from "../../../../mem_eval_workbench/frontend/js/core/dom.js";
import {
  batchKindInfo,
  countRate,
  duration,
  fmtShortBatchDate,
  formatClockDuration,
  formatElapsedSeconds,
  percent,
  sampleLabel,
  sourceLabel,
  sourceTag,
} from "../../../../mem_eval_workbench/frontend/js/core/format.js";
import {
  parseHashRoute,
  resolveNavSection,
  shouldDeferDefaults,
} from "../../../../mem_eval_workbench/frontend/js/core/router.js";
import { state } from "../../../../mem_eval_workbench/frontend/js/core/state.js";
import {
  filterStandaloneTasks,
  paginateItems,
  renderChildRow,
  renderPaginationBar,
  renderProgressCell,
  renderStandaloneRow,
  renderSuiteRows,
} from "../../../../mem_eval_workbench/frontend/js/pages/tasks-list-render.js";

function createMockStorage() {
  const store = new Map();
  return {
    get length() { return store.size; },
    key(i) { return [...store.keys()][i] ?? null; },
    getItem(k) { return store.has(k) ? store.get(k) : null; },
    setItem(k, v) { store.set(k, String(v)); },
    removeItem(k) { store.delete(k); },
    clear() { store.clear(); },
  };
}

test("format utilities handle edge values, durations, and source tags", () => {
  assert.equal(percent(null), "—");
  assert.equal(percent(82.346), "82.35%");
  assert.equal(percent(82.3), "82.3%");
  assert.equal(countRate({ completed: 3, planned: 12 }), 25);
  assert.equal(countRate({ completed: 0, planned: 0 }), null);
  assert.equal(formatElapsedSeconds(42), "42 秒");
  assert.equal(formatElapsedSeconds(125), "2 分 05 秒");
  assert.equal(formatElapsedSeconds(3665), "1 时 01 分 05 秒");
  assert.equal(formatClockDuration(3661), "1h 01m 01s");
  assert.equal(formatClockDuration(125), "2m 05s");
  assert.equal(formatClockDuration(null), "—");
  assert.equal(duration({ started: "2026-01-01T00:00:00Z", ended: "2026-01-01T00:02:30Z" }), "2 分 30 秒");
  assert.match(sourceTag({ trigger_source: "daily_schedule" }), /每日例行/);
  const manualWeekly = { routine_plan: "weekly_locomo", trigger: "manual", trigger_source: "routine" };
  assert.match(sourceTag(manualWeekly), /周例行（手动）/);
  assert.match(sourceLabel(manualWeekly), /手动/);
  const info = batchKindInfo({ ...manualWeekly, batch_id: "2026-12-12_10-09-53" });
  assert.equal(info.title, "12-12 周例行");
  assert.match(info.triggerText, /手动/);
  assert.equal(info.subtitle, "每周评测");
  assert.equal(sourceLabel({trigger_source: "weekly_schedule"}), "周六定时触发");
  assert.equal(sourceLabel({ trigger_source: "profile_suite", daily_is_sweep: true }), "控制台发起参数扫描");
});

test("dom helpers escape XSS payloads and build unified diff URLs", () => {
  assert.equal(
    escapeHTML(`<script>alert("x&'y")</script>`),
    "&lt;script&gt;alert(&quot;x&amp;&#39;y&quot;)&lt;/script&gt;",
  );
  assert.equal(opt(`a"b`, `<x>`, `a"b`), `<option value="a&quot;b" selected>&lt;x&gt;</option>`);
  assert.match(badge({ status: "running" }), /class="badge running"/);
  assert.match(badge({ status: "completed" }), />已完成</);
  assert.match(badge({ status: "partial" }), />部分完成</);
  assert.match(badge({ status: "time_boxed" }), />达到时间上限</);
  assert.match(badge({ status: "incomplete" }), />未完成</);
  assert.doesNotMatch(header("任务管理"), /small|actions|undefined/);
  assert.match(header("<Title>", "<Sub>"), /&lt;Title&gt;.*&lt;Sub&gt;/);

  assert.equal(buildUnifiedDiffUrl("task:t1", "task:t2"), "/diffs/t1/t2");
  assert.equal(
    buildUnifiedDiffUrl("daily:2026-05-01/runA", "daily:2026-05-02/runB"),
    "/daily-diffs/2026-05-01/runA/2026-05-02/runB",
  );
  assert.equal(
    buildUnifiedDiffUrl("daily:2026-05-01/runA", "task:t9"),
    "/task-vs-daily-diff/t9/2026-05-01/runA",
  );
  assert.equal(
    buildUnifiedDiffUrl("task:t9", "daily:2026-05-01/runA"),
    "/task-vs-daily-diff/t9/2026-05-01/runA/task-base",
  );
  assert.equal(buildUnifiedDiffUrl("invalid", "task:t1"), "");
});

test("speculative views expire, respect invalidation and become durable only on validation", () => {
  const storage = createMockStorage();
  const key = "profiles";
  const entry = warmViewCache(key, { plans: [] });
  assert.equal(readViewCache(key, storage), entry);
  assert.equal(entry.expires - entry.at, 30000);
  entry.expires = Date.now() - 1;
  assert.equal(readViewCache(key, storage), null);
  warmViewCache(key, { plans: [] });
  invalidateViewCache(key, storage);
  assert.equal(readViewCache(key, storage), null);
  warmViewCache(key, { plans: [] });
  writeViewCache(key, { plans: ["daily"] }, storage);
  viewCache.clear();
  assert.deepEqual(readViewCache(key, storage).value.plans, ["daily"]);
  invalidateViewCache(key, storage);
});

test("cache supports stale-while-revalidate persistence, prefix invalidation, and task peek", () => {
  const storage = createMockStorage();
  invalidateViewCache("", storage);

  assert.equal(shouldPersistCacheKey("tasks"), true);
  assert.equal(shouldPersistCacheKey("task:abc"), true);
  assert.equal(shouldPersistCacheKey("suite:batch-1"), true);
  assert.equal(shouldPersistCacheKey("ephemeral-only"), false);

  writeViewCache("tasks", { items: [{ id: "t1", name: "Task 1" }] }, storage);
  writeViewCache("task:t2", { id: "t2", name: "Task 2" }, storage);
  assert.ok(storage.getItem(SESSION_CACHE_PREFIX + "tasks"));

  viewCache.clear();
  const rehydrated = readViewCache("tasks", storage);
  assert.equal(rehydrated.value.items[0].id, "t1");
  assert.equal(peekTaskCache("t1", storage)?.task.name, "Task 1");
  assert.equal(peekTaskCache("t2", storage)?.task.name, "Task 2");
  assert.equal(peekTaskCache("missing", storage), null);

  invalidateViewCache("task:", storage);
  assert.equal(readViewCache("task:t2", storage), null);
  assert.ok(readViewCache("tasks", storage));

  persistDefaultsToSession({ subjects: { agent_memory: { label: "Agent Memory" } } }, storage);
  assert.equal(hydrateDefaultsFromSession(storage)?.subjects?.agent_memory?.label, "Agent Memory");

  invalidateViewCache("", storage);
  assert.equal(readViewCache("tasks", storage), null);
});

test("router parses hash routes and resolves nav sections", () => {
  assert.deepEqual(parseHashRoute(""), { page: "tasks", id: "", query: "", routeKey: "tasks/" });
  assert.deepEqual(parseHashRoute("#/task/abc123?tab=logs#anchor"), {
    page: "task",
    id: "abc123",
    query: "tab=logs",
    routeKey: "task/abc123",
  });

  assert.equal(resolveNavSection("configs"), "config");
  assert.equal(resolveNavSection("profile-edit"), "config");
  assert.equal(resolveNavSection("storage"), "storage");
  assert.equal(resolveNavSection("daily"), "daily");
  assert.equal(resolveNavSection("launch"), "tasks");

  assert.equal(shouldDeferDefaults("daily"), true);
  assert.equal(shouldDeferDefaults("storage"), true);
  assert.equal(shouldDeferDefaults("profile-diff"), true);
  assert.equal(shouldDeferDefaults("tasks"), false);
  assert.equal(shouldDeferDefaults("configs"), false);
  assert.equal(shouldDeferDefaults("environments"), false);
  assert.equal(shouldDeferDefaults("launch"), false);
  assert.equal(shouldDeferDefaults("task"), false);
  assert.equal(shouldDeferDefaults("suite"), false);
});

test("extractErrorMessage unwraps FastAPI error envelopes, string errors, details, and fallbacks without [object Object]", () => {
  for (const fn of [extractErrorMessage, extractExplorerErrorMessage]) {
    const cases = [
      [{ error: { code: "bad_request", message: "参数非法", request_id: "abc" } }, "fallback", "参数非法"],
      [{ error: { code: "conflict", request_id: "req-1" } }, "fallback", "conflict"],
      [{ error: {} }, "服务响应异常（HTTP 500）", "服务响应异常（HTTP 500）"],
      [{ error: "旧错误" }, "fallback", "旧错误"],
      [{ detail: "校验失败" }, "fallback", "校验失败"],
      [{ detail: [{ loc: ["body", "roles", "memory_llm"], msg: "field required" }] }, "fallback", "body.roles.memory_llm: field required"],
      [{ detail: { message: "嵌套详情错误" } }, "fallback", "嵌套详情错误"],
      [{ message: "顶层消息" }, "fallback", "顶层消息"],
      [null, "服务响应异常（HTTP 502）", "服务响应异常（HTTP 502）"],
      [undefined, "请求失败 (500)", "请求失败 (500)"],
      [{}, "默认兜底", "默认兜底"],
    ];
    for (const [payload, fallback, expected] of cases) {
      const actual = fn(payload, fallback);
      assert.equal(actual, expected);
      assert.equal(actual.includes("[object Object]"), false);
    }
  }
});

test("tasks list helpers filter orphan batch mirrors, paginate, format concise titles, and gate compare checkboxes", () => {
  assert.equal(fmtShortBatchDate("2026-12-11_00-00-16"), "12-11");
  assert.equal(fmtShortBatchDate("2026-12-11"), "12-11");

  const routineInfo = batchKindInfo({
    batch_id: "2026-12-11_00-00-16",
    kind: "daily_routine",
    trigger_source: "daily_schedule",
    sut_source: { repo_label: "openJiuwen/agent-memory", ref: "mem2.0" },
  });
  assert.equal(routineInfo.title, "12-11 每日例行");
  assert.equal(routineInfo.fullTitle, "2026-12-11 00:00:16 每日例行");

  const weeklyInfo = batchKindInfo({
    batch_id: "2026-12-12_00-00-08", trigger_source: "weekly_schedule",
  });
  assert.equal(weeklyInfo.title, "12-12 周例行");
  assert.equal(weeklyInfo.fullTitle, "2026-12-12 00:00:08 周例行");

  const prSuiteInfo = batchKindInfo({
    batch_id: "2026-12-10_11-42-51",
    kind: "custom_suite",
    trigger_source: "profile_suite",
    sut_source: { repo_label: "openJiuwen/agent-memory", ref: "PR#576" },
  });
  assert.equal(prSuiteInfo.title, "PR#576 · 对比实验");

  const standalone = filterStandaloneTasks([
    { id: "orphan1", daily_batch_id: "2026-12-10_14-48-18", daily_routine: false },
    { id: "routine1", daily_batch_id: null, daily_routine: true },
    { id: "real1", daily_batch_id: null, daily_routine: false },
  ]);
  assert.deepEqual(standalone.map((t) => t.id), ["real1"]);

  const items = Array.from({ length: 23 }, (_, idx) => idx + 1);
  const p1 = paginateItems(items, 1, 10);
  assert.deepEqual([p1.page, p1.totalPages, p1.start, p1.end, p1.slice.length], [1, 3, 1, 10, 10]);
  const pClamped = paginateItems(items, 99, 10);
  assert.deepEqual([pClamped.page, pClamped.start, pClamped.end, pClamped.slice.length], [3, 21, 23, 3]);
  assert.match(renderPaginationBar(p1), /共 <strong>23<\/strong> 条/);

  state.settings = { samples: [] };
  const prevExpanded = new Set(state.expandedSuites);
  state.expandedSuites.clear();
  try {
    const partialFormalHtml = renderSuiteRows({
      batch_id: "2026-12-05_00-00-13",
      kind: "daily_routine",
      trigger_source: "daily",
      is_formal_daily: true,
      is_official_main: true,
      active: false,
      status: "partial",
      completed_targets: 3,
      total_targets: 4,
      report_count: 4,
      primary_score: 56.07,
      targets: [],
    }, [], { compareMode: false });
    assert.match(partialFormalHtml, /data-delete-suite="2026-12-05_00-00-13"/);
    assert.match(partialFormalHtml, /data-protected-formal="1"/);
    assert.match(partialFormalHtml, />部分完成</);

    const taskFixture = {
      id: "1170f2c5abcdef",
      status: "succeeded",
      has_report: true,
      completed: 1,
      planned: 1,
      score: 100,
      started: "2026-12-09T01:52:34+00:00",
      ended: "2026-12-09T01:53:34+00:00",
      config: { name: "Agent Memory · baseline_top50", subject_id: "agent_memory", cutoff: 50, sample: "one" },
    };
    const cleanRow = renderStandaloneRow(taskFixture, { compareMode: false });
    assert.equal(cleanRow.includes("data-compare="), false);
    assert.match(cleanRow, /row-leading-dot/);
    assert.match(cleanRow, /1m 00s/);
    assert.match(cleanRow, /1\/1 题/);
    assert.equal(cleanRow.includes("progress-bar"), false);

    assert.match(renderProgressCell(5, 10, "running"), /progress-bar/);
    assert.match(renderProgressCell(null, null, "queued"), /排队中/);
    const liveQeRunning = renderProgressCell(null, null, "running", {
      history_build: { total: 108, succeeded: 29, running: 4 },
      query_eval: { total: 422, succeeded: 284, running: 8 },
    });
    assert.match(liveQeRunning, /progress-bar/);
    assert.match(liveQeRunning, /284\/422 题/);
    assert.match(liveQeRunning, /67\.3%/);
    assert.match(liveQeRunning, /构建历史 29\/108（4 并发）/);
    const liveQeAfterBuildDone = renderProgressCell(null, null, "running", {
      history_build: { total: 108, succeeded: 108, running: 0 },
      query_eval: { total: 422, succeeded: 284, running: 8 },
    });
    assert.match(liveQeAfterBuildDone, /progress-bar/);
    assert.equal(liveQeAfterBuildDone.includes("构建历史"), false);
    const liveHbOnly = renderProgressCell(null, null, "running", {
      history_build: { total: 108, succeeded: 29, running: 4 },
      query_eval: { total: 422, succeeded: 0, running: 0 },
    });
    assert.match(liveHbOnly, /构建历史 29\/108/);
    assert.match(liveHbOnly, /4 并发 · 待答 422 题/);
    const hbRunning = renderProgressCell(0, 1152, "running", {
      history_build: { total: 111, succeeded: 3, running: 32 },
    });
    assert.match(hbRunning, /构建历史 3\/111/);
    assert.match(hbRunning, /32 并发 · 待答 1152 题/);
    assert.equal(hbRunning.includes("progress-bar"), false);
    assert.equal(renderProgressCell(10, 10, "succeeded").includes("progress-bar"), false);

    const activeChildHtml = renderChildRow({
      batch_id: "2026-12-14_10-36-00",
      run_dir: "2026-12-14_10-36-00/agent_memory__baseline_top50",
      run_name: "agent_memory__baseline_top50",
      subject_id: "agent_memory",
      subject_name: "Agent Memory",
      config_group: "baseline_top50",
      status: "running",
      is_running: true,
      succeeded: null,
      planned: null,
      jobs: {
        history_build: { total: 108, succeeded: 29, running: 4 },
        query_eval: { total: 422, succeeded: 284, running: 8 },
      },
      cache: {
        llm: { hits: 95, total: 100, hit_rate_percent: 95.0 },
        embedding: { hits: 88, total: 100, hit_rate_percent: 88.0 },
      },
    }, []);
    assert.match(activeChildHtml, /284\/422 题/);
    assert.match(activeChildHtml, /LLM缓存 95%/);
    assert.match(activeChildHtml, /Emb缓存 88%/);

    const queuedChildHtml = renderChildRow({
      batch_id: "2026-12-14_10-36-00",
      run_dir: "2026-12-14_10-36-00/mnemotree__mnemotree_default_top50",
      run_name: "mnemotree__mnemotree_default_top50",
      subject_id: "mnemotree",
      subject_name: "mnemotree",
      config_group: "mnemotree_default_top50",
      status: "queued",
      is_running: false,
      succeeded: null,
      planned: null,
    }, []);
    assert.match(queuedChildHtml, /排队中/);
    assert.match(queuedChildHtml, /等待执行/);

    state.expandedSuites.add("2026-12-14_10-36-00");
    const activeSuiteHtml = renderSuiteRows({
      batch_id: "2026-12-14_10-36-00",
      kind: "comparison",
      trigger_source: "profile_suite",
      active: true,
      status: "running",
      completed_targets: 0,
      total_targets: 4,
      report_count: 0,
      cache: {
        llm: { hits: 95, total: 100, hit_rate_percent: 95.0 },
        embedding: { hits: 88, total: 100, hit_rate_percent: 88.0 },
      },
      targets: [
        {
          batch_id: "2026-12-14_10-36-00",
          run_dir: "2026-12-14_10-36-00/agent_memory__baseline_top50",
          run_name: "agent_memory__baseline_top50",
          subject_id: "agent_memory",
          subject_name: "Agent Memory",
          config_group: "baseline_top50",
          status: "running",
          is_running: true,
          jobs: { query_eval: { total: 422, succeeded: 284 } },
        },
        {
          batch_id: "2026-12-14_10-36-00",
          run_dir: "2026-12-14_10-36-00/mnemotree__mnemotree_default_top50",
          run_name: "mnemotree__mnemotree_default_top50",
          subject_id: "mnemotree",
          subject_name: "mnemotree",
          config_group: "mnemotree_default_top50",
          status: "queued",
          is_running: false,
        },
      ],
    }, []);
    assert.match(activeSuiteHtml, /0\/4 目标完成/);
    assert.match(activeSuiteHtml, /LLM 缓存 <strong>95%<\/strong>/);
    assert.match(activeSuiteHtml, /Embedding 缓存 <strong>88%<\/strong>/);
    assert.match(activeSuiteHtml, /等待执行/);

    const compareRow = renderStandaloneRow(taskFixture, { compareMode: true });
    assert.match(compareRow, /data-compare="task:1170f2c5abcdef"/);
  } finally {
    state.expandedSuites = prevExpanded;
  }
});

test("view cache evicts the least recently accessed view and stores the payload once", () => {
  const storage = createMockStorage();
  invalidateViewCache("", storage);
  for (let i = 0; i < 32; i++) writeViewCache(`task:${i}`, { id: i }, storage);
  readViewCache("task:0", storage);
  writeViewCache("task:32", { id: 32 }, storage);
  assert.equal(viewCache.size, 32);
  assert.ok(viewCache.has("task:0"));
  assert.ok(!viewCache.has("task:1"));
  const saved = JSON.parse(storage.getItem(SESSION_CACHE_PREFIX + "task:1"));
  assert.ok(!("sig" in saved));
  assert.equal(readViewCache("task:1", storage).sig, JSON.stringify(saved.value));
  invalidateViewCache("", storage);
});

test("sample labels describe explicit selections independently of preset names", () => {
  assert.equal(sampleLabel({view: "dataset", quotas: {locomo_refined: {single_fact_recall: 190}}}), "自选样本 · 按数据集");
  assert.equal(sampleLabel({view: "dimension"}), "自选样本 · 按测试维度");
  assert.equal(sampleLabel("daily"), "历史题集");
});
