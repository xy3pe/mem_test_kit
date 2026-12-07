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
  if (!(await group.evaluate((el) => el.open))) await group.locator("summary").click();
  const handle = page.locator('.flow-splitter[data-sidebar="library"]');
  const names = group.locator("button.flow-item > strong:only-child");
  async function checkNames() {
    const clipped = await names.evaluateAll((labels) => labels.filter((el) =>
      el.scrollWidth > el.clientWidth || el.scrollHeight > el.clientHeight
    ).map((el) => el.textContent));
    assert.ok(await names.count(), "expected single-label components in the library");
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
  await group.getByRole("button", { name: "隐私规则", exact: true }).click();
  assert.equal(await page.locator(".flow-inspector h3").innerText(), "隐私规则");
});
