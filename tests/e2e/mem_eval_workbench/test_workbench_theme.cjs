const assert = require("node:assert/strict");
const test = require("node:test");
const {batch, origin, python, workbench} = require("./workbench_fixture.cjs");

test("sandboxed trend follows the workbench on load and live changes without resetting filters", async t => {
  const {page} = await workbench(t, 1440, "tasks");
  const {html, csp} = JSON.parse(python(`
import json
from mem_eval_workbench.reporting.trend_html import render_daily_trend_html
from mem_eval_workbench.server.middleware import select_csp
rows = [dict(run_date="2026-12-12", subject_id="agent", subject_name="Agent Memory",
             config_group="baseline_top50", overall_mean_score_percent=58.38,
             retrieval_p95_ms=48, selection_key="daily-v1-422", is_complete=True)]
print(json.dumps(dict(html=render_daily_trend_html({"primary_rows": rows}),
                      csp=select_csp("/daily-reports/daily-trend.html"))))
`));
  await page.route("**/api/daily-reports?*", route => route.fulfill({json: {
    has_trend: true, days: [{date: batch, runs: []}],
  }}));
  await page.route("**/daily-reports/daily-trend.html?*", route => route.fulfill({
    contentType: "text/html", body: html, headers: {"Content-Security-Policy": csp},
  }));
  const toggle = page.locator("#theme-toggle");
  await toggle.click();
  await page.goto(origin + "/#/daily");
  const frame = page.frameLocator("#daily-trend-frame");
  await frame.locator(".trend-point").first().waitFor();
  const checkTheme = async theme => {
    await frame.locator(`html[data-theme="${theme}"]`).waitFor({timeout: 3000});
    const colors = await frame.locator("main").evaluate(main => ({
      heading: getComputedStyle(main.querySelector("#chart-heading")).color,
      panels: [".toolbar", ".card", ".chart-wrap"].map(selector =>
        getComputedStyle(main.querySelector(selector)).backgroundColor),
    }));
    const surface = await page.locator(".daily-head .btn").evaluate(async el => {
      await Promise.all(el.getAnimations().map(animation => animation.finished));
      return getComputedStyle(el).backgroundColor;
    });
    assert.deepEqual(colors.panels, Array(3).fill(surface), "embedded surfaces match the workbench");
    assert.equal(colors.heading, await page.locator(".daily-head h1").evaluate(el => getComputedStyle(el).color));
  };
  await checkTheme("dark");
  const metric = frame.locator('[data-metric="retrieval_p95"]');
  await metric.click();
  await toggle.click();
  await checkTheme("light");
  await toggle.click();
  await checkTheme("dark");
  assert.equal(await metric.getAttribute("aria-pressed"), "true");
});

test("memory explorer inherits the workbench palette and keeps the current scope", async t => {
  const {page} = await workbench(t, 1024, "tasks");
  await page.route("**/api/explorer", r => r.fulfill({json: {tasks: [], mcp: true}}));
  await page.route("**/api/explorer/mcp/*", r => r.fulfill({json: {items: [], count: 0}}));
  await page.goto(origin + "/#/storage?task=mcp");
  const frame = page.frameLocator(".mi-mcp-frame");
  const field = frame.locator('input[name="space"]');
  await field.fill("example");
  await page.setViewportSize({width: 320, height: 800});
  assert.ok(await page.locator(".mi-mcp-host").evaluate(host =>
    host.clientHeight > 0 && host.clientHeight >= host.querySelector("iframe").clientHeight),
  "narrow workbench must show the embedded explorer without clipping it");
  assert.ok(await frame.locator("body").evaluate(el => el.scrollWidth <= innerWidth));
  for (const theme of ["dark", "light"]) {
    await page.locator("#theme-toggle").click();
    const parent = await page.locator("body").evaluate(el => getComputedStyle(el).backgroundColor);
    const child = await frame.locator("body").evaluate(el => {
      const style = getComputedStyle(el);
      return {scheme: style.colorScheme, background: style.backgroundColor};
    });
    assert.deepEqual(child, {scheme: theme, background: parent});
    assert.equal(await field.inputValue(), "example");
  }
});
