// Fully intercepted browser fixtures. No listening port, model or live workbench required.
const assert = require("node:assert/strict");
const {execFileSync} = require("node:child_process");
const {readFile} = require("node:fs/promises");
const path = require("node:path");
const test = require("node:test");
const {chromium} = require("playwright");

const root = path.resolve(__dirname, "../../..");
const frontend = path.join(root, "mem_eval_workbench/frontend");
const origin = "http://workbench.invalid";
const batch = "2026-12-12_10-09-53";
const python = source => execFileSync(process.env.PYTHON_BIN || "python", ["-c", source], {
  cwd: root, encoding: "utf8", maxBuffer: 4 * 1024 * 1024,
});

let browser;
let fixtures;
test.before(async () => {
  fixtures = JSON.parse(python(`
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from fastapi.testclient import TestClient
from mem_eval_workbench.server import WorkbenchConfig, create_app
with TemporaryDirectory() as tmp:
    root = Path(tmp)
    reports = root / "bench" / "reports"
    reports.mkdir(parents=True)
    (root / "sut").mkdir()
    config = WorkbenchConfig(bench=root / "bench", sut=root / "sut", root=root / "tasks",
                             daily_reports=reports, enable_scheduler=False)
    with TestClient(create_app(config)) as client:
        print(json.dumps({url: client.get(url).raise_for_status().json() for url in
                          ("/api/defaults", "/api/routine-plans", "/api/system-profiles")}))
`));
  browser = await chromium.launch({channel: process.env.PLAYWRIGHT_CHANNEL || "chrome"});
});
test.after(() => browser?.close());

async function openPage(t, width = 1440) {
  const page = await browser.newPage({viewport: {width, height: 900}, serviceWorkers: "block"});
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(12000);
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  return page;
}

async function workbench(t, width, routeName) {
  const page = await openPage(t, width);
  let succeeded = 1;
  const reports = ["a", "b"].map(letter => ({
    id: letter.repeat(32), config: {name: letter, sample: "mini", cutoff: 50},
    status: "succeeded", has_report: true,
  }));
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin || route.request().method() !== "GET") return route.abort();
    const key = url.pathname;
    if (key === "/") return route.fulfill({path: path.join(frontend, "index.html")});
    if (key.startsWith("/static/")) return route.fulfill({path: path.join(frontend, key.slice(8))});
    if (key === "/api/tasks") return route.fulfill({json: reports});
    const target = {
      run_dir: batch + "/baseline", subject_name: "Agent Memory", is_running: true,
      status: "running", planned: 100, succeeded, jobs: {query_eval: {total: 100, succeeded}},
    };
    const active = {active: true, batch_id: batch, targets: [target], status: "running"};
    const suite = {...active, kind: "weekly_routine", completed_targets: 0, total_targets: 1, report_count: 0};
    if (key === "/api/daily/runs") return route.fulfill({json: {runs: [suite], active}});
    if (key === "/api/daily/runs/active") return route.fulfill({json: active});
    if (Object.hasOwn(fixtures, key)) return route.fulfill({json: fixtures[key]});
    return route.fulfill({status: 404, json: {}});
  });
  await page.goto(origin + "/#/" + routeName);
  return {page, advance: () => { succeeded = 37; }};
}

for (const expanded of [false, true]) {
  test(`live progress preserves focus and report selection (schedule expanded=${expanded})`, async t => {
    const {page, advance} = await workbench(t, 1440, expanded ? "tasks?schedule=1" : "tasks");
    const progress = page.locator(".tree-live-row");
    await progress.getByText("1/100", {exact: true}).waitFor();
    await page.locator("#compare-mode-toggle").click();
    const baseline = page.locator('[data-compare="task:' + "a".repeat(32) + '"]');
    await baseline.check();
    const table = await page.locator(".task-table").elementHandle();
    const filter = page.getByRole("button", {name: "隐藏失败"});
    await filter.focus();
    advance();
    await progress.getByText("37/100", {exact: true}).waitFor();
    assert.ok(await filter.evaluate(el => document.activeElement === el), "polling moved keyboard focus");
    assert.ok(await table.evaluate(el => el.isConnected), "polling replaced the task table");
    assert.ok(await baseline.isChecked(), "polling discarded the selected report");
  });
}

test("task dashboard fills wide screens with balanced gutters", async t => {
  const {page} = await workbench(t, 2541, "tasks");
  await page.locator(".task-table").waitFor();
  for (const width of [2541, 1920, 1440, 1280, 1024, 768, 390]) {
    await page.setViewportSize({width, height: 1208});
    const panel = await page.locator(".tasks-panel-head").evaluate(el => {
      const rect = el.closest(".panel").getBoundingClientRect();
      const root = document.documentElement;
      return {
        left: rect.left,
        right: root.clientWidth - rect.right,
        overflow: root.scrollWidth - root.clientWidth,
      };
    });
    assert.ok(panel.left > 0 && panel.left <= 40, `task panel left gutter is ${panel.left}px at ${width}px`);
    assert.ok(Math.abs(panel.left - panel.right) <= 1, "task panel should stay centered");
    assert.ok(panel.overflow <= 1, "task dashboard should not scroll horizontally");
  }
});

test("mobile task search has room for a meaningful query", async t => {
  const {page} = await workbench(t, 390, "tasks");
  const search = page.getByRole("searchbox", {name: "搜索任务或批次"});
  const bounds = await search.boundingBox();
  assert.ok(bounds.width >= 180, `search width was ${bounds.width}px`);
});

test("all subject filters fit on the narrow launch page", async t => {
  const {page} = await workbench(t, 320, "launch");
  await page.locator("#launch-profile-list .launch-profile-card").first().waitFor();
  const right = await page.locator("#launch-subj-pills button").last().evaluate(el => el.getBoundingClientRect().right);
  assert.ok(right <= 321, `last filter ends at ${right}px on a 320px viewport`);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
});

test("offline question paging, sorting, filtering and CSV operate on all matching rows", async t => {
  const page = await openPage(t);
  await page.context().setOffline(true);
  const html = python(`
from tests.unit.mem_eval_workbench.reporting.test_daily_report import _sample_run_data
from mem_eval_workbench.reporting.daily_report import build_daily_report, render_daily_report_html
report = build_daily_report(_sample_run_data(), generated_at="2026-12-01T00:00:00+08:00")
report["1_test_subject"]["selection"]["question_count"] = 60
section = report["3_question_results_and_accuracy"]
source = section["questions"][0]
section["questions"] = [
    dict(source, index=i, query_id=f"fixture-{i:02d}", score=(60-i)/60,
         question=("selected" if i % 2 == 0 else "excluded") + f" question {i}")
    for i in range(1, 61)
]
print(render_daily_report_html(report))
`);
  await page.setContent(html);
  const rows = page.locator("#q-detail-table tr.q-row");
  const visible = page.locator("#q-detail-table tr.q-row:visible");
  await page.locator("#q-pager-info").getByText(/共 60 条/).waitFor();
  const initialCount = await rows.count();
  assert.equal(await visible.count(), 25);
  await page.locator("#q-next-page").click();
  assert.equal(await visible.first().getAttribute("data-qid"), "fixture-26");
  await page.locator("#q-sort").selectOption("score_asc");
  assert.equal(await visible.first().getAttribute("data-qid"), "fixture-60");
  await page.locator("#q-search").fill("SELECTED");
  await page.locator("#q-pager-info").getByText(/共 30 条/).waitFor();
  await visible.first().locator(".diag-toggle").click();
  await page.locator(".diag-row:visible").getByText(/selected question 60/).first().waitFor();
  const downloading = page.waitForEvent("download");
  await page.locator("#q-export-csv").click();
  const csv = await readFile(await (await downloading).path(), "utf8");
  const lines = csv.trimEnd().split(/\r?\n/).slice(1);
  const ids = lines.map(line => line.match(/fixture-\d+/)?.[0]);
  assert.deepEqual(ids, Array.from({length: 30}, (_, i) => "fixture-" + String(60 - i * 2).padStart(2, "0")));
  assert.equal(initialCount, 25, "off-screen questions should not create live DOM rows");
});

test("offline comparisons page all changed questions and find off-page IDs", async t => {
  const page = await openPage(t);
  await page.context().setOffline(true);
  const [diff, summary] = JSON.parse(python(`
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from tests.unit.mem_eval_workbench.reporting.test_daily_summary import _make_subject_report, _write_json
from mem_eval_workbench.reporting.summary import build_task_comparison, render_daily_summary_html
from mem_eval_workbench.reporting.diff import diff_runs, render_daily_diff_html
with TemporaryDirectory() as tmp:
    inputs = []
    for i in (0, 1):
        ident = ("a" if i else "b") * 32
        folder = Path(tmp) / ident / "run"
        rows = [("sample", f"item-{n:03}", "single_fact_recall", float(i), bool(i), "succeeded", "a")
                for n in range(60)]
        doc = _make_subject_report(q_outcomes=rows, config_group=f"test-{i}")
        _write_json(folder / "daily_eval_report.json", doc)
        (folder / "daily_eval_report.html").write_text("test")
        inputs.append((ident, f"Test {i}", folder))
    print(json.dumps([render_daily_diff_html(diff_runs(inputs[0][2],inputs[1][2])),
                      render_daily_summary_html(build_task_comparison(inputs))], ensure_ascii=False))
`));
  for (const [html, table, input, row] of [
    [diff, "#diff-table", "#diff-search", "tr.q-row"],
    [summary, "table.diff-table", "[data-diff-search]", "tr.diff-row"],
  ]) {
    await page.setContent(html);
    const grid = page.locator(table).first();
    await grid.evaluate(el => { el.closest("details").open = true; });
    const rows = grid.locator(row);
    assert.equal(await rows.count(), 25);
    await page.locator(input).first().fill("item-059");
    await rows.first().getByText("item-059", {exact: true}).first().waitFor();
    assert.equal(await rows.count(), 1);
    await rows.first().click();
    assert.ok(await grid.locator("tr.detail-row, tr.diag-row").first().isVisible());
  }
});

test("trend labels distinguish close scores and keep weekly navigation separate", async t => {
  const {page} = await workbench(t, 1920, "tasks");
  const [trend, weeklyTrend, multiWeek] = JSON.parse(python(`
import json
from mem_eval_workbench.reporting.trend_html import render_daily_trend_html
rows = [
    dict(run_date=f"2026-12-{day:02d}", subject_id=name, subject_name=name,
         config_group=group, overall_mean_score_percent=score, retrieval_p95_ms=score,
         retrieval_local_p95_ms=score, add_turn_p50_ms=score, add_effective_turn_ms=score, user_e2e_p50_s=score,
         report_html=f"{day}/{group}/daily_eval_report.html",
         selection_key="shared", is_complete=True, commit=f"version{day}", config_fingerprint=f"config{day}")
    for name, group, score in [
        ("Agent Memory", "baseline_top50", 65.10),
        ("Agent Memory", "infer_false_keyword_top50", 65.11),
        ("Resurface", "resurface_default_top50", 65.12),
        ("mnemotree", "mnemotree_default_top50", 65.13),
    ] for day in [5, 12]
]
weeks = [dict(row, week="2026-W50" if row["run_date"] == "2026-12-12" else "2026-W49") for row in rows]
# Competitors completed in the scheduled batch. Agent Memory completed in the rerun.
weekly = [dict(row, date_dir="2026-12-12_10-09-53" if row["subject_id"] == "Agent Memory" else "2026-12-12")
          for row in reversed(weeks) if row["week"] == "2026-W50"]
print(json.dumps([
    render_daily_trend_html({"primary_rows": rows, "archived_rows": []}),
    render_daily_trend_html({"period": "weekly", "primary_rows": weekly, "archived_rows": []}),
    render_daily_trend_html({"period": "weekly", "primary_rows": weeks, "archived_rows": []}),
]))
`));
  let weeklyDocument = weeklyTrend;
  const periods = [];
  await page.route("**/api/daily-reports?*", route => route.fulfill({json: {
    has_trend: true, days: [{date: "2026-12-12", runs: []}],
  }}));
  await page.route("**/daily-reports/daily-trend.html?*", route => {
    const period = new URL(route.request().url()).searchParams.get("period");
    periods.push(period);
    return route.fulfill({contentType: "text/html", body: period === "weekly" ? weeklyDocument : trend});
  });
  await page.goto(origin + "/#/daily");
  const frame = page.frameLocator("#daily-trend-frame");
  const labels = frame.locator(".trend-end-label");
  await frame.locator("#trend-svg .trend-point").first().waitFor();
  const checkChart = async () => {
    const styles = await frame.locator("main").evaluate(main => {
      const chart = main.querySelector("#chart-heading");
      const cards = main.querySelector("#kpi-cards");
      const series = [...main.querySelectorAll("#trend-svg .trend-series:not(.trend-end-label)")];
      return {
        cardsFirst: cards.getBoundingClientRect().bottom <= chart.getBoundingClientRect().top,
        cards: [...cards.querySelectorAll(".label")].map(el => el.textContent),
        legend: [...main.querySelectorAll(".legend-item span")].map(el => el.textContent),
        details: [...main.querySelectorAll("#primary-tbody tr")].slice(0, 4).map(row => row.cells[1].textContent),
        keys: series.map(group => {
          const point = group.querySelector(".trend-point");
          const line = group.querySelector("path[fill='none']");
          const label = group.querySelector("[data-label]").dataset.label;
          const card = [...cards.querySelectorAll(".label")].find(el => el.textContent === label);
          const legend = [...main.querySelectorAll(".legend-item")].find(el => el.dataset.series === group.dataset.series);
          return {
            label, shape: point.getAttribute("d"), color: getComputedStyle(point).fill,
            stroke: line ? getComputedStyle(line).stroke : getComputedStyle(point).fill,
            dash: line ? getComputedStyle(line).strokeDasharray : "none",
            card: getComputedStyle(card.querySelector("path")).fill,
            legend: getComputedStyle(legend.querySelector("path:last-child")).fill,
          };
        }),
      };
    });
    assert.ok(styles.cardsFirst, "summary cards should be above the chart");
    assert.equal(styles.keys.length, 4);
    const groups = ["baseline_top50", "infer_false_keyword_top50", "resurface_default_top50", "mnemotree_default_top50"];
    assert.deepEqual(await frame.locator(".config-id").allTextContents(), groups);
    assert.deepEqual(styles.cards, styles.legend);
    assert.deepEqual(styles.cards, styles.keys.map(key => key.label));
    assert.ok(styles.details.every((name, i) => name.includes(groups[i])));
    assert.equal(await labels.count(), 4);
    assert.equal(await frame.locator("#chart-legend").isVisible(), true);
    assert.equal(new Set(styles.keys.map(s => s.shape)).size, 4);
    assert.equal(new Set(styles.keys.map(s => s.color)).size, 4);
    for (const key of styles.keys) {
      assert.equal(key.dash, "none");
      assert.equal(key.color, key.stroke);
      assert.equal(key.color, key.card);
      assert.equal(key.color, key.legend);
    }
    return styles.keys;
  };
  const checkMetrics = async expected => {
    const metrics = frame.locator("#metric-tabs button");
    assert.equal(await metrics.count(), 6);
    for (const button of await metrics.all()) {
      await button.click();
      assert.equal(await button.getAttribute("aria-pressed"), "true");
      assert.deepEqual(await checkChart(), expected);
    }
    await metrics.first().click();
  };
  const dailyStyles = await checkChart();
  await checkMetrics(dailyStyles);
  assert.equal(await labels.count(), 4);
  assert.doesNotMatch(await frame.locator("#trend-svg").textContent(), /version|config12/);
  await frame.locator("#trend-changes summary").click();
  assert.match(await frame.locator("#trend-changes ul").textContent(), /version/);
  await frame.locator("#trend-changes summary").click();
  const bounds = await labels.locator("text").evaluateAll(nodes => nodes.map(el => el.getBoundingClientRect().y).sort((a,b) => a-b));
  assert.ok(bounds.slice(1).every((y, i) => y - bounds[i] >= 16), "close scores must have separate labels");
  assert.match((await labels.allTextContents()).join(" "), /65\.10%/);
  assert.ok(await frame.locator("#trend-svg").evaluate(el => el.getBoundingClientRect().width > 1500));
  await frame.locator("#trend-svg .trend-point").last().hover();
  assert.match(await frame.locator("#chart-popover").textContent(), /同期其他配置/);
  await frame.locator(".legend-item").first().hover();
  assert.equal(await frame.locator(".trend-series.is-muted:not(.trend-end-label)").count(), 3);
  await frame.locator(".legend-item").first().click();
  assert.equal(await labels.count(), 3);
  await frame.locator('[data-metric="retrieval_p95"]').click();
  assert.match(await labels.first().textContent(), /ms/);
  await page.getByRole("link", {name: "周评", exact: true}).click();
  await page.waitForURL("**/#/daily?period=weekly");
  await frame.locator('[data-period="2026-W50"]').first().waitFor({state: "attached"});
  assert.equal(await frame.locator("#chart-heading").textContent(), "综合均分趋势");
  assert.equal(await frame.locator("#trend-svg .trend-bar").count(), 0);
  assert.equal(await frame.locator("#auto-scale-wrap").isVisible(), true);
  assert.equal(await frame.locator(".trend-point").count(), 4);
  const baselineLink = frame.locator('.trend-end-label[data-series*="baseline_top50"] a');
  assert.equal(await baselineLink.getAttribute("href"), "12/baseline_top50/daily_eval_report.html");
  assert.equal(await baselineLink.getAttribute("target"), "_blank");
  assert.equal(await labels.locator("a path").count(), 4);
  await page.context().route("**/daily-reports/*/*/daily_eval_report.html", route => route.fulfill({body: "report"}));
  const reportOpened = page.waitForEvent("popup");
  await baselineLink.locator("text").click();
  const popup = await reportOpened;
  await popup.waitForURL(origin + "/daily-reports/12/baseline_top50/daily_eval_report.html", {timeout: 5000});
  await popup.close();
  assert.equal(await frame.locator(".trend-series:not(.trend-end-label) path[fill='none']").count(), 0);
  assert.match(await frame.locator("#trend-svg").textContent(), /2026-W50/);
  await frame.locator("#show-incomplete").check();
  assert.equal(await frame.locator('[data-period="2026-W50"]').count(), 4);
  await frame.locator("#show-incomplete").uncheck();
  await frame.locator(".trend-point").last().hover();
  assert.match(await frame.locator("#chart-popover").textContent(), /同期其他配置/);
  assert.deepEqual(periods, ["daily", "weekly"]);
  await checkMetrics(dailyStyles);
  await page.locator("#theme-toggle").click();
  await frame.locator('html[data-theme="dark"]').waitFor();
  const dark = await checkChart();
  assert.notDeepEqual(dark, dailyStyles);
  await page.setViewportSize({width: 390, height: 844});
  await frame.locator("#trend-svg").evaluate(el => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.ok(await frame.locator("body").evaluate(el => el.scrollWidth <= innerWidth + 1));
  await frame.locator(".legend-item").first().click();
  assert.equal(await labels.count(), 3);
  await frame.locator(".legend-item").first().click();
  assert.equal(await labels.count(), 4);
  weeklyDocument = multiWeek;
  await page.reload();
  await labels.nth(3).waitFor();
  assert.equal(await frame.locator(".trend-series:not(.trend-end-label) path[fill='none']").count(), 4);
  await checkMetrics(dark);
  assert.ok(await frame.locator("body").evaluate(el => el.scrollWidth <= innerWidth + 1));
  await page.locator("#theme-toggle").click();
  await frame.locator('html[data-theme="light"]').waitFor();
  assert.deepEqual(await checkChart(), dailyStyles);
});

test("trend period has a single highlighted link with no navigation underline", async t => {
  const {page} = await workbench(t, 1440, "tasks");
  await page.route("**/api/daily-reports?*", route => route.fulfill({json: {days: []}}));
  await page.goto(origin + "/#/daily?period=weekly");
  const periods = page.getByRole("navigation", {name: "评测周期"});
  const checkPeriod = async (name, subtitle) => {
    await periods.locator('[aria-current="page"]').filter({hasText: name}).waitFor();
    await periods.getByText(name === "周评" ? "日评" : "周评").hover();
    assert.equal(await periods.locator("[aria-current]").count(), 1);
    assert.match(await page.locator(".daily-head small").textContent(), subtitle);
    const [active, idle] = await periods.evaluate(el => {
      const read = link => {
        const css = getComputedStyle(link);
        return {
          bg: css.backgroundColor, color: css.color, weight: Number(css.fontWeight),
          bottom: css.borderBottomColor, top: css.borderTopColor, decoration: css.textDecorationLine,
        };
      };
      return [read(el.querySelector('[aria-current="page"]')), read(el.querySelector("a:not([aria-current])"))];
    });
    assert.notEqual(active.bg, idle.bg);
    assert.notEqual(active.color, idle.color);
    assert.ok(active.weight > idle.weight);
    for (const link of [active, idle]) {
      assert.equal(link.bottom, link.top, "period picker inherited the main navigation underline");
      assert.equal(link.decoration, "none");
    }
    assert.equal(await page.locator('.mast nav [aria-current="page"]').textContent().then(s => s.trim()), "评测趋势");
  };
  await checkPeriod("周评", /LoCoMo/);
  await periods.getByText("日评").click();
  await checkPeriod("日评", /每日/);
  await page.locator("#theme-toggle").click();
  await page.setViewportSize({width: 390, height: 844});
  await page.getByRole("tab", {name: /报告归档/}).click();
  await periods.getByText("周评").click();
  await page.waitForURL("**/#/daily?period=weekly&tab=archive");
  await checkPeriod("周评", /LoCoMo/);
  assert.equal(await page.getByRole("tab", {name: /报告归档/}).getAttribute("aria-selected"), "true");
});
