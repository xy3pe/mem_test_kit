const assert = require("node:assert/strict");
const test = require("node:test");
const {chromium} = require("playwright");

test("the expanded question picker stays inside its panel and clear of the launch bar", async (t) => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const base = process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744";
  for (const viewport of [{width: 2560, height: 1080}, {width: 1366, height: 768}, {width: 390, height: 844}]) {
    const page = await browser.newPage({viewport});
    await page.goto(base + "/#/launch?query_ids=01493427");
    const trigger = page.getByRole("button", {name: /选择题目/});
    await trigger.click();
    const menu = page.locator(".target-menu");
    const last = menu.getByRole("checkbox").last();
    await last.waitFor();
    const layout = await menu.evaluate(el => ({
      bottom: el.getBoundingClientRect().bottom,
      panelBottom: el.closest("section").getBoundingClientRect().bottom,
      barTop: document.querySelector(".launch-bar").getBoundingClientRect().top,
    }));
    assert.ok(layout.bottom <= Math.min(layout.panelBottom, layout.barTop),
      `展开列表在 ${viewport.width}px 下超出面板或被提交栏遮挡 ${JSON.stringify(layout)}`);
    assert.ok(layout.bottom <= viewport.height + 1, "首次展开时结果列表应在视口内");
    await last.check();
    assert.equal(await last.isChecked(), true);
    await last.press("Escape");
    assert.equal(await menu.isHidden(), true);
    assert.equal(await trigger.getAttribute("aria-expanded"), "false");
    await page.close();
  }
});

test("launch shares one selection across dataset and dimension views", async (t) => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(6000);
  const base = process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744";
  const requests = [];
  await page.route("**/api/launch", route => {
    requests.push(route.request().postDataJSON());
    return route.fulfill({status: 400, json: {error: "测试已拦截启动请求"}});
  });
  await page.goto(base + "/#/launch?sample=one");
  const panel = page.locator("section").filter({has: page.getByRole("heading", {name: /评测题集/})});
  const submit = page.locator("#launch-submit");
  const {samples} = await (await page.request.get(base + "/api/defaults")).json();
  const capacity = samples.full.quotas;
  async function capture() {
    await Promise.all([page.waitForResponse(r => new URL(r.url()).pathname === "/api/launch"), submit.click()]);
    await page.getByText("测试已拦截启动请求", {exact: true}).waitFor();
    return requests.at(-1).sample;
  }
  await panel.getByRole("button", {name: "按数据集", exact: true}).waitFor();
  assert.equal(await capture(), "one");
  await panel.getByRole("button", {name: "清空", exact: true}).click();
  assert.equal(await submit.isDisabled(), true);
  const source = Object.keys(capacity)[0];
  await panel.locator(`label:has(input[data-group="${source}"])`).click();
  assert.deepEqual(await capture(), {view: "dataset", quotas: {[source]: capacity[source]}});
  await panel.getByRole("button", {name: "按测试维度", exact: true}).click();
  assert.deepEqual(await capture(), {view: "dimension", quotas: {[source]: capacity[source]}});
  await panel.getByRole("button", {name: "清空", exact: true}).click();
  const dimension = Object.keys(capacity[source])[0];
  await panel.locator(`label:has(input[data-group="${dimension}"])`).click();
  const quotas = Object.fromEntries(Object.entries(capacity).filter(([, row]) => row[dimension])
    .map(([key, row]) => [key, {[dimension]: row[dimension]}]));
  const plans = page.locator('input[name="launch_profile"]');
  await plans.nth(1).check();
  assert.deepEqual(await capture(), {view: "dimension", quotas});
  assert.equal(requests.at(-1).profile_ids.length, 2);
  await plans.nth(1).uncheck();
  await panel.getByRole("button", {name: "定向题单", exact: true}).click();
  const picker = panel.getByRole("button", {name: /选择题目/});
  await picker.click();
  const search = panel.getByRole("searchbox", {name: "搜索题目"});
  const results = panel.getByRole("group", {name: "匹配题目"});
  await search.fill("postcards");
  await results.getByRole("checkbox", {name: /01493427/}).check();
  await search.fill("conv-47#q0007");
  await results.getByRole("checkbox", {name: /conv-47#q0007/}).check();
  await search.press("Escape");
  assert.deepEqual(await capture(), {kind: "targeted", query_ids: ["01493427", "conv-47#q0007"]});
  await panel.getByText("编辑 ID 列表", {exact: true}).click();
  const ids = panel.getByRole("textbox", {name: "题目 ID 列表"});
  assert.equal(await ids.inputValue(), "01493427\nconv-47#q0007");
  await ids.fill("01493427，conv-47#q0007;test-a；test-b、test-c\ntest-a\t01493427");
  await picker.click();
  await search.fill("conv-47#q0007");
  const option = results.getByRole("checkbox", {name: /conv-47#q0007/});
  assert.equal(await option.isChecked(), true);
  await option.uncheck();
  await search.fill("test-d；test-e,test-d");
  await panel.getByRole("button", {name: "将输入的 2 个 ID 加入题单"}).click();
  await search.press("Escape");
  await panel.getByRole("button", {name: "移除 test-b", exact: true}).click();
  assert.deepEqual(await capture(), {kind: "targeted", query_ids: ["01493427", "test-a", "test-c", "test-d", "test-e"]});
  await ids.fill("");
  assert.equal(await submit.isDisabled(), true);
  await panel.getByRole("button", {name: "按测试维度", exact: true}).click();
  assert.deepEqual(await capture(), {view: "dimension", quotas});
  await panel.getByRole("button", {name: "全选", exact: true}).click();
  assert.equal(await capture(), "full");
  await page.setViewportSize({width: 390, height: 844});
  await panel.locator('[data-preset="mini"]').click();
  assert.equal(await capture(), "mini");
  assert.equal(await panel.locator(".sample-toolbar").evaluate(el => el.scrollWidth <= el.clientWidth + 1), true);
  await page.goto(base + "/#/launch?query_ids=from-report-a,from-report-b");
  await panel.getByRole("button", {name: "定向题单", exact: true, pressed: true}).waitFor();
  assert.deepEqual(await capture(), {kind: "targeted", query_ids: ["from-report-a", "from-report-b"]});
  await picker.click();
  await search.fill("知识更新");
  await results.getByRole("checkbox").first().waitFor();
  assert.equal(await panel.locator(".target-menu").evaluate(el => el.scrollWidth <= el.clientWidth + 1), true);
});
