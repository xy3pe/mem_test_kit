// Run with the local workbench online and Playwright available to Node.
const assert = require("node:assert/strict");
const test = require("node:test");
const { chromium } = require("playwright");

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
