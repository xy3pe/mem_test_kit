// Fully intercepted browser fixtures. No listening port, model or live workbench required.
const assert = require("node:assert/strict");
const {execFileSync} = require("node:child_process");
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
  // Playwright's default light emulation overrides the iframe's inherited color scheme.
  await page.emulateMedia({colorScheme: null});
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
    if (key === "/explorer") return route.fulfill({path: path.join(frontend, "explorer/index.html")});
    if (key.startsWith("/explorer/")) return route.fulfill({path: path.join(frontend, key)});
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

module.exports = {batch, openPage, origin, python, workbench};
