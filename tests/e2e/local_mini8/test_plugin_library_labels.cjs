// Run with the local workbench online and Playwright available to Node.
const assert = require("node:assert/strict");
const test = require("node:test");
const { chromium } = require("playwright");

test("LLM preset is required in the canvas for every subject", async (t) => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const origin = process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744";
  for (const [subject, required] of [["agent_memory", 5], ["resurface", 5], ["mnemotree", 2]]) {
    const page = await browser.newPage();
    page.setDefaultTimeout(10000);
    await page.goto(new URL("/#/profile-new?subject=" + subject, origin).href);
    const errors = page.locator("#plan-errors");
    const locate = errors.locator('[data-locate="llm.default"]');
    await locate.click();
    assert.equal(await errors.getByRole("button").count(), required);
    const select = page.getByRole("combobox", {name: /模型预设（必选）/});
    assert.equal(await select.inputValue(), "");
    const preset = await select.locator("option").nth(1).getAttribute("value");
    await select.selectOption(preset);
    await locate.waitFor({state: "hidden"});
    assert.ok((await page.locator(".plan-roles dd").count()) > 0);
    await select.selectOption("");
    await locate.waitFor();
    if (subject === "mnemotree") {
      await errors.locator('[data-locate="name"]').click();
      await page.getByRole("textbox", {name: "方案名称"}).fill("必选模型验证");
      await page.getByRole("button", {name: "完成", exact: true}).click();
      const submitted = [];
      await page.route("**/api/system-profiles", route => {
        submitted.push(route.request().postDataJSON());
        return route.fulfill({status: 400, json: {error: "测试拦截提交"}});
      });
      await page.locator("#save-profile").click();
      assert.deepEqual(submitted, []);
      await select.selectOption(preset);
      await page.locator("#save-profile").click();
      await errors.getByText("测试拦截提交").waitFor();
      assert.equal(submitted[0].preferred_model_profile_id, preset);
    }
    await page.close();
  }
});

test("an imported plan updates the canvas and exports its native configuration", async (t) => {
  const browser = await chromium.launch({ channel: "chrome" });
  t.after(() => browser.close());
  const page = await browser.newPage();
  const origin = process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744";
  await page.goto(new URL("/#/profile-new?subject=agent_memory", origin).href);
  await page.getByRole("button", {name: "功能清单", exact: true}).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("searchbox").fill("include_archived");
  await dialog.getByRole("button", {name: "时序检索", exact: true}).click();
  assert.equal(await page.locator(".flow-inspector h3").innerText(), "时序检索");
  page.setDefaultTimeout(10000);
  const open = page.getByRole("button", {name: "查看纯文本", exact: true});
  await open.click();
  const box = dialog.getByRole("textbox", {name: "原生 YAML", exact: true});
  const plan = "chunker:\n  default:\n    target: recursive";
  const apply = dialog.getByRole("button", {name: "载入画布"});
  await box.fill(plan + "\nchunker: {}");
  await apply.click();
  await dialog.getByRole("alert").filter({hasText: "重复"}).waitFor();
  await box.fill(plan);
  await apply.click();
  await dialog.waitFor({state: "hidden"});
  const missingModel = page.locator('[data-locate="llm.default"]');
  await missingModel.click();
  const choose = page.locator('select[data-plan="model"]');
  assert.equal(await choose.inputValue(), "");
  const preset = await choose.locator("option").nth(1).getAttribute("value");
  await choose.selectOption(preset);
  await open.click();
  await page.waitForFunction(() => document.querySelector("dialog textarea")?.value.includes("recursive"));
  assert.match(await box.inputValue(), /chunker:\n +default:\n +target: recursive/);
  await apply.click();
  await dialog.waitFor({state: "hidden"});
  await page.locator('.flow-card[data-node="llm.default"]').click();
  assert.equal(await choose.inputValue(), preset);
});

test("component names remain readable when the library is resized or stacked", async (t) => {
  const browser = await chromium.launch({ channel: "chrome" });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1600, height: 900 } });
  const origin = process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744";
  await page.goto(new URL("/#/profile-new?subject=agent_memory", origin).href);

  const group = page.locator('.flow-library details[data-stage="写入与构建"]');
  if (!(await group.evaluate((el) => el.open))) await group.locator(":scope > summary").click();
  const handle = page.locator('.flow-splitter[data-sidebar="library"]');
  const names = group.locator(".flow-item :is(strong, code), summary code");
  async function checkNames() {
    const clipped = await names.evaluateAll((labels) => labels.filter((el) =>
      el.scrollWidth > el.clientWidth || el.scrollHeight > el.clientHeight
    ).map((el) => el.textContent));
    assert.ok(await names.count(), "expected component names and code identifiers in the library");
    assert.deepEqual(clipped, [], "these component names are clipped");
  }

  await handle.hover();
  const rect = await handle.boundingBox();
  const x = rect.x + rect.width / 2;
  const y = Math.max(0, rect.y) + 12;
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + 240, y, { steps: 4 });
  await page.mouse.up();
  assert.ok(Number(await handle.getAttribute("aria-valuenow")) > 300);
  await checkNames();
  await handle.press("Home");
  assert.equal(await handle.getAttribute("aria-valuenow"), await handle.getAttribute("aria-valuemin"));
  await checkNames();
  await page.setViewportSize({ width: 390, height: 844 });
  await handle.waitFor({ state: "hidden" });
  await checkNames();
  await group.getByRole("button", { name: /隐私规则/ }).click();
  assert.equal(await page.locator(".flow-inspector h3").innerText(), "隐私规则");
  assert.equal(await page.locator(".flow-inspector header code").innerText(), "privacy.default");
});

test("library groups reflect the unit role and search preserves the original expansion", async (t) => {
  const browser = await chromium.launch({ channel: "chrome" });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const origin = process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744";
  await page.goto(new URL("/#/profile-new?subject=agent_memory", origin).href);
  const library = page.locator(".flow-library");
  const search = library.getByRole("searchbox");
  await search.waitFor();
  const stages = library.locator("[data-stage]");
  assert.equal(await stages.count(), 5);
  for (const stage of await stages.all()) assert.ok(await stage.locator(":scope > [data-section]").count());
  const entries = library.locator(".flow-item");
  const invalid = await entries.evaluateAll(buttons => buttons.filter(button => {
    const section = button.closest("[data-section]");
    const code = button.hasAttribute("data-impl") ? section?.querySelector("summary code") : button.querySelector("code");
    return !section || !/^[a-zA-Z_][\w.]*$/.test(code?.textContent || "");
  }).map(button => button.textContent));
  assert.deepEqual(invalid, []);
  const writer = library.locator('[data-stage="写入与构建"]');
  await writer.locator(":scope > summary").click();
  assert.equal(await writer.locator(":scope > summary").innerText(), "写入");
  const sectionNames = await library.locator("summary").allTextContents();
  assert.ok(sectionNames.every(name => !name.includes("与")));
  const implementations = name => writer.locator(`[data-section="写入与构建/${name}"] [data-impl]`);
  assert.deepEqual(await implementations("演进器").locator("code").allTextContents(),
    ["schema_orchestrating", "orchestrating_evaluation", "dynamic"]);
  assert.deepEqual(await implementations("抽取器").locator("code").allTextContents(),
    ["entity_schema", "llm", "agent_llm", "team_llm"]);
  const special = writer.locator('[data-section="写入与构建/专项"]');
  assert.ok(await special.getByRole("button", { name: /树形记忆/ }).isVisible());
  await special.locator(":scope > summary").click();
  await search.fill("PRIVACY.DEFAULT");
  assert.equal(await entries.count(), 1);
  const privacy = entries.first();
  assert.ok(await privacy.isVisible());
  assert.equal(await privacy.locator(".flow-optional").innerText(), "可选");
  await search.fill("");
  assert.ok(await writer.evaluate(el => el.open));
  assert.equal(await special.evaluate(el => el.open), false);
  await search.fill("evolver.default");
  assert.ok(await entries.count() > 1);
  assert.equal(await entries.locator(".flow-optional").count(), 0);
  await search.fill("dynamic");
  const evolver = library.locator('[data-impl="dynamic"]');
  const port = page.locator(".flow-port");
  await evolver.dragTo(port, { targetPosition: { x: 10, y: 10 } });
  assert.equal(await page.locator(".flow-inspector header code").innerText(), "evolver.default");
  assert.equal(await page.locator('[data-node="evolver.default"] small').innerText(), "dynamic");
  await search.fill("fulltext_store.schema_entities");
  assert.equal(await entries.count(), 1);
  assert.equal(await entries.locator(".flow-optional").innerText(), "可选");
  await search.fill("fulltext_store.default");
  assert.equal(await entries.locator(".flow-optional").count(), 0);
});

test("native profiles and the SDK YAML editor use their own code identifiers", async (t) => {
  const browser = await chromium.launch({ channel: "chrome" });
  t.after(() => browser.close());
  const origin = process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744";
  for (const subject of ["mnemotree", "resurface"]) {
    const page = await browser.newPage();
    await page.goto(new URL("/#/profile-new?subject=" + subject, origin).href);
    const native = page.locator('.flow-library [data-related="native"]');
    await native.click();
    assert.equal(await page.locator(".flow-inspector header code").innerText(), "method.system_params");
    assert.equal(await page.locator('.flow-library [data-related="engine"] code').textContent(), subject);
    assert.equal(await page.locator('.flow-library [data-related="retriever.default"] code').textContent(), "cutoff");
    await page.close();
  }
  const page = await browser.newPage();
  await page.goto(new URL("/#/config?subject=agent_memory&profile=sdk", origin).href);
  const shelf = page.locator("#sdk-editor .flow-library");
  await shelf.getByRole("searchbox").fill("schema_temporal_enabled");
  const temporal = shelf.locator('[data-unit="temporal"]');
  assert.equal(await temporal.locator("code").innerText(), "globals.schema_temporal_enabled");
  assert.equal(await temporal.locator(".flow-optional").innerText(), "可选");
});
