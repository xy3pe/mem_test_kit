const assert = require("node:assert/strict");
const test = require("node:test");
const {chromium} = require("playwright");

const base = process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744";

test("a busy batch permits preparation, but submission needs idle status and an explicit click", async (t) => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1680, height: 920}});
  page.setDefaultTimeout(12000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const requests = [];
  let busy = true;
  const active = () => ({active: busy, batch_id: "2026-12-12_10-09-53"});
  await page.route("**/api/daily/runs", route => {
    if (route.request().method() === "GET") return route.fulfill({json: {runs: [], active: active()}});
    requests.push(route.request().postDataJSON());
    busy = true;
    return route.fulfill({status: 409, json: {error: "测试批次占用"}});
  });
  await page.route("**/api/daily/runs/active", route => {
    if (busy === null) return route.fulfill({status: 503, json: {}});
    return route.fulfill({json: active()});
  });
  await page.goto(base + "/#/tasks?schedule=1");
  await page.getByRole("link", {name: /查看进度/}).waitFor();
  const weekly = page.getByRole("link", {name: "运行一次LoCoMo 周评"});
  await weekly.click();
  const run = page.locator("#routine-editor-run");
  await page.getByRole("link", {name: /查看进度/}).waitFor();
  assert.equal(await run.isHidden(), true);
  assert.match(await page.locator("#routine-run-hint").textContent(), /结束后可运行/);
  await page.getByRole("button", {name: "仅 baseline_top50"}).click();
  const selected = page.locator('input[name="routine_target"]:checked');
  assert.equal(await selected.count(), 1);
  busy = null;
  await page.getByText(/正在自动重试/).waitFor();
  assert.equal(await run.isHidden(), true);
  busy = false;
  await run.waitFor();
  assert.equal(await selected.count(), 1);
  assert.equal(requests.length, 0);
  await run.click();
  await page.getByText("测试批次占用").waitFor();
  assert.equal(await run.isHidden(), true);
  assert.equal(requests.length, 1);
  const [payload] = requests;
  assert.equal(payload.routine_plan, "weekly_locomo");
  assert.deepEqual(payload.targets, ["agent_memory__baseline_top50"]);
  assert.equal(payload.sampling_preset, "locomo_refined_full");
  assert.equal(payload.enabled, undefined);
  assert.equal(payload.trigger_at, undefined);
  await page.setViewportSize({width: 390, height: 844});
  const panel = page.locator(".routine-launch");
  assert.ok(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1), "周评表单不应横向溢出");
  await page.getByRole("link", {name: "工作日日评"}).click();
  await page.getByRole("heading", {name: /工作日日评/}).waitFor();
  assert.notEqual(await page.locator('select[name="sampling_preset"]').inputValue(), "locomo_refined_full");
  assert.deepEqual(errors, []);
});

test("custom launch can use all LoCoMo questions without mixing daily quotas or schedule identity", async (t) => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  let payload;
  await page.route("**/api/launch", route => {
    payload = route.request().postDataJSON();
    return route.fulfill({status: 400, json: {error: "测试拦截"}});
  });
  await page.goto(base + "/#/launch?sample=one");
  await page.getByRole("button", {name: /LoCoMo 全量/}).click();
  assert.equal(await page.locator("#launch-sample-count").textContent(), "已选 1382 题");
  await page.locator("#launch-submit").click();
  await page.getByText("测试拦截").waitFor();
  assert.equal(payload.sample, "locomo_refined_full");
  assert.equal(payload.routine_plan, undefined);
  await page.getByRole("button", {name: "按数据集"}).click();
  assert.match(await page.locator("#launch-sample-count").textContent(), /已选 1 \/ 1174 题/);
});

test("the expanded panel updates availability while keeping schedule edits intact", async (t) => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1366, height: 800}});
  page.setDefaultTimeout(12000);
  const active = {active: true, batch_id: "2026-12-12_10-09-53"};
  await page.route("**/api/daily/runs", route => route.fulfill({json: {runs: [], active}}));
  await page.route("**/api/daily/runs/active", route => route.fulfill({json: active}));
  await page.goto(base + "/#/tasks?schedule=1");
  const progress = page.getByRole("link", {name: /查看进度/});
  await progress.waitFor();
  await page.locator('[data-routine-edit="daily"]').click();
  const time = page.locator('[name="trigger_at"]');
  await time.fill("05:37");
  active.active = false;
  await progress.waitFor({state: "hidden"});
  assert.equal(await time.inputValue(), "05:37");
  assert.equal(await page.locator("#routine-editor-save").isEnabled(), true);
  await page.getByRole("button", {name: "取消", exact: true}).click();
  assert.equal(await time.isHidden(), true);
});
