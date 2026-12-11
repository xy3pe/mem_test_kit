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
  countRate,
  duration,
  formatClockDuration,
  formatElapsedSeconds,
  percent,
  sourceLabel,
  sourceTag,
} from "../../../../mem_eval_workbench/frontend/js/core/format.js";
import {
  parseHashRoute,
  redirectLegacyRoute,
  resolveNavSection,
} from "../../../../mem_eval_workbench/frontend/js/core/router.js";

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
  assert.match(sourceTag({ trigger_source: "daily_schedule" }), /每日定时/);
  assert.equal(sourceLabel({ trigger_source: "profile_suite", daily_is_sweep: true }), "控制台发起参数扫描");
});

test("dom helpers escape XSS payloads and build unified diff URLs", () => {
  assert.equal(
    escapeHTML(`<script>alert("x&'y")</script>`),
    "&lt;script&gt;alert(&quot;x&amp;&#39;y&quot;)&lt;/script&gt;",
  );
  assert.equal(opt(`a"b`, `<x>`, `a"b`), `<option value="a&quot;b" selected>&lt;x&gt;</option>`);
  assert.match(badge({ status: "running" }), /class="badge running"/);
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

test("router parses hash routes, resolves nav sections, and retires legacy #/config routes", () => {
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

  assert.equal(redirectLegacyRoute("reports", "", ""), "#/tasks");
  assert.equal(redirectLegacyRoute("config", "", ""), "#/configs");
  assert.equal(redirectLegacyRoute("config", "prof-1", ""), "#/configs?profile=prof-1");
  assert.equal(redirectLegacyRoute("copy", "", "subject=agent_memory"), "#/profile-new?subject=agent_memory");
  assert.equal(redirectLegacyRoute("configs", "", ""), null);
  assert.equal(redirectLegacyRoute("tasks", "", ""), null);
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
