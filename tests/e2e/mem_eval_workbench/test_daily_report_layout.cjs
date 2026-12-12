const assert = require("node:assert/strict");
const {execFileSync} = require("node:child_process");
const path = require("node:path");
const test = require("node:test");
const {chromium} = require("playwright");

test("all visible question fields fit the report, including an expanded question", async t => {
  const root = path.resolve(__dirname, "../../..");
  const html = execFileSync(process.env.PYTHON_BIN || "python", ["-c", `
from tests.unit.mem_eval_workbench.reporting.test_daily_report import _sample_run_data
from mem_eval_workbench.reporting.daily_report import build_daily_report, render_daily_report_html
report = build_daily_report(_sample_run_data(), generated_at="2026-12-01T00:00:00+08:00")
report["3_question_results_and_accuracy"]["questions"][0]["error"] = "LONG_ERROR_" * 30
print(render_daily_report_html(report))
`], {cwd: root, env: {...process.env, PYTHONPATH: root}, encoding: "utf8"});
  const browser = await chromium.launch({channel: process.env.PLAYWRIGHT_CHANNEL || "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.setContent(html);
  const table = page.locator("#q-detail-table");
  for (const width of [390, 1024, 1280, 1366, 1440, 1920, 2560]) {
    await page.setViewportSize({width, height: 900});
    const frame = await page.locator("main").boundingBox();
    assert.ok(frame.width <= 1536 && Math.abs(2 * frame.x + frame.width - width) <= 1,
      `report should stay compact and centered at ${width}px: ${JSON.stringify(frame)}`);
    if (width >= 1024) {
      const overflow = await page.locator("#s4 .scroll, #s5 .scroll").evaluateAll(
        panels => panels.filter(panel => panel.scrollWidth > panel.clientWidth + 1)
          .map(panel => panel.querySelector("th")?.textContent));
      assert.deepEqual(overflow, [], `Token and timing tables must fit at ${width}px`);
    }
    for (const view of ["overview", "latency", "token", "all"]) {
      await page.locator(`[data-view-set="${view}"]`).click();
      const row = table.locator(".q-row:visible").first();
      const toggle = row.locator(".diag-toggle");
      if (await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
      const layout = await table.evaluate(el => {
        const wrap = el.parentElement;
        const row = el.querySelector("tr.q-row:not([hidden])");
        const cells = [...row.cells].filter(cell => cell.getClientRects().length);
        const bounds = wrap.getBoundingClientRect();
        return {
          overflow: wrap.scrollWidth - wrap.clientWidth,
          width: bounds.width,
          fields: cells.length,
          clipped: cells.filter(cell => cell.scrollWidth > cell.clientWidth + 1).map(cell => cell.cellIndex),
          grouped: el.classList.contains("q-fields"),
          labelled: cells.every(cell => Boolean(cell.dataset.heading)),
          columns: el.tHead.rows[0].cells.length,
        };
      });
      const message = `${width}px ${view}: ${JSON.stringify(layout)}`;
      assert.ok(layout.overflow <= 1 && frame.width - layout.width <= 50, message);
      assert.deepEqual(layout.clipped, [], message);
      if (view === "all") assert.equal(layout.fields, layout.columns, message);
      if (layout.grouped) assert.ok(layout.labelled, message);
    }
  }
});
