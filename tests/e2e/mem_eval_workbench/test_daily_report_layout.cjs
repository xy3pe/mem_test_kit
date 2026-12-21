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

test("nested detail tables do not corrupt outer colspan, inner columns, empty row, CSV, or console memory links", async t => {
  const root = path.resolve(__dirname, "../../..");
  const html = execFileSync(process.env.PYTHON_BIN || "python", ["-c", `
from tests.unit.mem_eval_workbench.reporting.test_daily_report import _sample_run_data
from mem_eval_workbench.reporting.daily_report import build_daily_report, render_daily_report_html
report = build_daily_report(_sample_run_data(), generated_at="2026-12-01T00:00:00+08:00")
for q in report["3_question_results_and_accuracy"]["questions"]:
    q["evidence_check"] = {"gold_items": [{"event_id": "D1:1", "timestamp": "2026-01-01", "persisted_in_store": True, "retrieved_in_top_k": True, "retrieved_rank": 1, "text": "Alice lives in Shanghai and works on long-horizon memory systems."}]}
    q["retrieved_contexts"] = [{"rank": 1, "is_gold": True, "score": 0.99, "timestamp": "2026-01-01", "content": "Alice lives in Shanghai and works on long-horizon memory systems."}]
raw = render_daily_report_html(report)
meta = '<meta name="mem-eval-workbench" content="1"><meta name="mem-eval-console-task" content="0123456789abcdef0123456789abcdef">'
print(raw.replace("</head>", meta + "</head>", 1))
`], {cwd: root, env: {...process.env, PYTHONPATH: root}, encoding: "utf8"});
  const browser = await chromium.launch({channel: process.env.PLAYWRIGHT_CHANNEL || "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1600, height: 900}});
  await page.setContent(html);
  const table = page.locator("#q-detail-table");
  const firstRow = table.locator("tbody > tr.q-row").first();
  await firstRow.click();

  for (const view of ["overview", "latency", "token", "all"]) {
    await page.locator(`[data-view-set="${view}"]`).click();
    const state = await table.evaluate(el => {
      const outerThs = [...el.tHead.rows[0].cells];
      const visThs = outerThs.filter(th => getComputedStyle(th).display !== "none");
      const diag = [...el.tBodies[0].children].find(tr => tr.classList.contains("diag-row") && !tr.hidden);
      const innerTables = diag ? [...diag.querySelectorAll("table")] : [];
      const innerFirstColSpans = innerTables.flatMap(t => [...t.tBodies[0].rows].map(r => r.cells[0].colSpan));
      const gold5thTh = innerTables[0]?.tHead?.rows[0]?.cells[4];
      const memSlot = diag?.querySelector(".q-mem-links");
      const onlyOv = el.querySelector("tbody > tr.q-row .only-ov");
      return {
        outerColCount: outerThs.length,
        visCount: visThs.length,
        grouped: el.classList.contains("q-fields"),
        minVisWidth: Math.min(...visThs.map(th => th.getBoundingClientRect().width)),
        diagColSpan: diag ? diag.firstElementChild.colSpan : -1,
        innerFirstColSpans,
        gold5thWidth: gold5thTh ? gold5thTh.getBoundingClientRect().width : 0,
        memLinkVisible: Boolean(memSlot && !memSlot.hidden && memSlot.textContent.includes("查看该样本记忆")),
        onlyOvDisplay: onlyOv ? getComputedStyle(onlyOv).display : null,
      };
    });
    assert.equal(state.diagColSpan, state.visCount, `${view}: diag colspan must match visible outer columns`);
    if (!state.grouped) {
      assert.ok(state.minVisWidth >= 28, `${view}: outer columns collapsed (${state.minVisWidth}px)`);
    }
    assert.ok(state.innerFirstColSpans.every(n => n === 1), `${view}: inner table colSpan corrupted`);
    assert.ok(state.gold5thWidth >= 200, `${view}: inner evidence text column crushed (${state.gold5thWidth}px)`);
    assert.equal(state.memLinkVisible, true, `${view}: console memory link must hydrate on lazy expand`);
    if (state.onlyOvDisplay !== null) {
      assert.equal(state.onlyOvDisplay, view === "overview" ? "inline" : "none", `${view}: .only-ov display mismatch`);
    }
  }

  // Verify CSV export header count is unaffected while a detail row with nested tables is open.
  const csvHeaderCount = await page.evaluate(() => {
    let captured = "";
    const origBlob = window.Blob;
    window.Blob = function (parts, opts) { captured = String(parts[0] || ""); return new origBlob(parts, opts); };
    const origCreate = URL.createObjectURL;
    URL.createObjectURL = () => "blob:mock";
    document.getElementById("q-export-csv").click();
    window.Blob = origBlob;
    URL.createObjectURL = origCreate;
    return captured.replace(/^\uFEFF/, "").split(/\r?\n/)[0].split(",").length;
  });
  const totalOuterCols = await table.evaluate(el => el.tHead.rows[0].cells.length);
  assert.equal(csvHeaderCount, totalOuterCols);

  // Verify empty filter row uses visible column count (not total columns) in overview view.
  await page.locator('[data-view-set="overview"]').click();
  await page.locator("#q-search").fill("__no_such_question_xyz__");
  const emptyCheck = await table.evaluate(el => {
    const vis = [...el.tHead.rows[0].cells].filter(th => getComputedStyle(th).display !== "none").length;
    const emptyRow = [...el.tBodies[0].children].find(tr => tr.classList.contains("empty-filter-row"));
    return { vis, hidden: emptyRow.hidden, colSpan: emptyRow.firstElementChild.colSpan };
  });
  assert.equal(emptyCheck.hidden, false);
  assert.equal(emptyCheck.colSpan, emptyCheck.vis);
});

test("overview table keeps short fields single-line and clamps long error text cleanly at 1440px+", async t => {
  const root = path.resolve(__dirname, "../../..");
  const html = execFileSync(process.env.PYTHON_BIN || "python", ["-c", `
from tests.unit.mem_eval_workbench.reporting.test_daily_report import _sample_run_data
from mem_eval_workbench.reporting.daily_report import build_daily_report, render_daily_report_html
report = build_daily_report(_sample_run_data(), generated_at="2026-12-18T12:00:00+08:00")
qs = report["3_question_results_and_accuracy"]["questions"]
qs[0].update({
    "index": 266,
    "query_id": "91b15a6e",
    "source_id": "longmemeval",
    "dataset_name": "LongMemEval",
    "canonical_family": "preference_personalization",
    "status": "blocked",
    "score": None,
    "result_label": "不通过(阻塞)",
    "diagnosis": {
        "code": "content_policy_blocked",
        "label": "内容安全拦截",
        "reason": "历史构建被上游内容审核拦截（content_policy · dedup.single @ b28cdea2）：upstream content policy blocked the sample",
    },
    "error": "历史构建被上游内容审核拦截（content_policy · dedup.single @ b28cdea2）：upstream content policy blocked the sample",
})
qs[1].update({
    "index": 269,
    "query_id": "beam:100k:10:contradiction_resolution:0",
    "source_id": "beam",
    "dataset_name": "BEAM",
    "canonical_family": "abstention",
    "status": "succeeded",
    "score": 0.5,
    "result_label": "0.500",
    "diagnosis": {
        "code": "answer_wrong_with_evidence",
        "label": "证据齐全但作答出错",
        "reason": "证据齐全但作答出错",
    },
})
print(render_daily_report_html(report))
`], {cwd: root, env: {...process.env, PYTHONPATH: root}, encoding: "utf8"});
  const browser = await chromium.launch({channel: process.env.PLAYWRIGHT_CHANNEL || "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.setContent(html);
  for (const width of [1440, 1920]) {
    await page.setViewportSize({width, height: 900});
    const metrics = await page.locator("#q-detail-table").evaluate(el => {
      const rows = [...el.querySelectorAll("tbody > tr.q-row:not([hidden])")];
      const blocked = rows[0];
      const scored = rows[1];
      const cellBox = (tr, idx) => {
        const td = tr.cells[idx];
        const r = td.getBoundingClientRect();
        const badge = td.querySelector(".badge");
        const br = badge ? badge.getBoundingClientRect() : null;
        return {
          w: Math.round(r.width),
          h: Math.round(r.height),
          lines: td.getClientRects().length,
          textLines: (() => {
            const target = td.querySelector(".cell-clip") || td;
            const range = document.createRange();
            range.selectNodeContents(target);
            return range.getClientRects().length;
          })(),
          badgeH: br ? Math.round(br.height) : null,
          clipped: td.scrollWidth > td.clientWidth + 1,
          innerClipped: Boolean(
            td.querySelector(".cell-clip") &&
              td.querySelector(".cell-clip").scrollWidth > td.querySelector(".cell-clip").clientWidth + 1,
          ),
        };
      };
      return {
        grouped: el.classList.contains("q-fields"),
        overflow: el.parentElement.scrollWidth - el.parentElement.clientWidth,
        blockedRowH: Math.round(blocked.getBoundingClientRect().height),
        beamRowH: Math.round(scored.getBoundingClientRect().height),
        s4RowH: Math.round(document.querySelector("#s4 table tbody tr")?.getBoundingClientRect().height || 0),
        idxCell: cellBox(blocked, 0),
        dsCell: cellBox(blocked, 2),
        famCell: cellBox(blocked, 3),
        statusCell: cellBox(blocked, 5),
        scoreCell: cellBox(scored, 6),
        resultCell: cellBox(blocked, 7),
        diagCell: cellBox(blocked, 26),
        beamDiagCell: cellBox(scored, 26),
        errCell: cellBox(blocked, 27),
      };
    });
    const msg = `${width}px: ${JSON.stringify(metrics)}`;
    assert.equal(metrics.grouped, false, msg);
    assert.ok(metrics.overflow <= 1, msg);
    assert.ok(metrics.blockedRowH <= 44, `long error row must stay single-line (was ${metrics.blockedRowH}px): ${msg}`);
    assert.ok(metrics.beamRowH <= 44, `BEAM long-ID row must stay single-line (was ${metrics.beamRowH}px): ${msg}`);
    assert.ok(
      Math.abs(metrics.beamRowH - metrics.s4RowH) <= 5,
      `question row height (${metrics.beamRowH}px) must match #s4 summary row height (${metrics.s4RowH}px): ${msg}`,
    );
    for (const key of ["idxCell", "dsCell", "famCell", "statusCell", "scoreCell", "resultCell", "diagCell", "beamDiagCell", "errCell"]) {
      assert.equal(metrics[key].clipped, false, `${key} clipped: ${msg}`);
    }
    assert.equal(metrics.dsCell.textLines, 1, `LongMemEval wrapped onto multiple lines: ${msg}`);
    assert.equal(metrics.dsCell.innerClipped, false, `LongMemEval truncated: ${msg}`);
    assert.ok(metrics.statusCell.badgeH <= 28, `status badge wrapped: ${msg}`);
    assert.ok(metrics.resultCell.badgeH <= 28, `result badge wrapped: ${msg}`);
    assert.ok(metrics.diagCell.badgeH <= 28, `diag badge wrapped: ${msg}`);
    assert.ok(metrics.beamDiagCell.badgeH <= 28, `BEAM diag badge wrapped: ${msg}`);

    // Verify zebra striping and full-row hover match the other wide tables (no split hover).
    const palette = await page.evaluate(() => {
      const resolve = expr => {
        const probe = document.createElement("div");
        probe.style.background = expr;
        document.body.appendChild(probe);
        const bg = getComputedStyle(probe).backgroundColor;
        probe.remove();
        return bg;
      };
      return {
        surface: resolve("var(--surface)"),
        surface2: resolve("var(--surface-2)"),
        hover: resolve("var(--surface-hover)"),
      };
    });
    const qRows = page.locator("#q-detail-table > tbody > tr.q-row:not([hidden])");
    // Move pointer away from the table first to verify rest zebra striping (odd=surface, even=surface-2).
    await page.mouse.move(0, 0);
    const restBgs = await qRows.evaluateAll(rows => rows.slice(0, 2).map(tr => ({
      trBg: getComputedStyle(tr).backgroundColor,
      tdBgs: [...tr.cells]
        .filter(td => getComputedStyle(td).display !== "none")
        .map(td => getComputedStyle(td).backgroundColor),
      padTop: getComputedStyle(tr.cells[0]).paddingTop,
      padBottom: getComputedStyle(tr.cells[0]).paddingBottom,
    })));
    assert.equal(restBgs[0].trBg, palette.surface, `${width}px row 0 rest bg: ${JSON.stringify(restBgs[0])}`);
    assert.equal(restBgs[1].trBg, palette.surface2, `${width}px row 1 rest bg: ${JSON.stringify(restBgs[1])}`);
    assert.equal(restBgs[0].padTop, "8px");
    assert.equal(restBgs[0].padBottom, "8px");
    for (const tdBg of restBgs[1].tdBgs) {
      assert.equal(tdBg, palette.surface2, `${width}px row 1 zebra mismatch: ${JSON.stringify(restBgs[1])}`);
    }
    // Hovering both row 0 (odd) and row 1 (even) must highlight EVERY visible cell uniformly.
    for (const rowIdx of [0, 1]) {
      await qRows.nth(rowIdx).hover();
      const bgs = await qRows.nth(rowIdx).evaluate(tr => ({
        trBg: getComputedStyle(tr).backgroundColor,
        tdBgs: [...tr.cells]
          .filter(td => getComputedStyle(td).display !== "none")
          .map(td => getComputedStyle(td).backgroundColor),
      }));
      assert.equal(bgs.trBg, palette.hover, `${width}px row ${rowIdx} tr hover bg: ${JSON.stringify(bgs)}`);
      for (const tdBg of bgs.tdBgs) {
        assert.equal(tdBg, palette.hover, `${width}px row ${rowIdx} split hover bg: ${JSON.stringify(bgs)}`);
      }
    }
  }
});

test("weekly trend x-axis displays human-readable dates instead of ISO week codes", async t => {
  const root = path.resolve(__dirname, "../../..");
  const html = execFileSync(process.env.PYTHON_BIN || "python", ["-c", `
from mem_eval_workbench.reporting.trend_html import render_daily_trend_html
rows = [
    dict(run_date="2026-12-12", week="2026-W50", subject_id="agent_memory", subject_name="Agent Memory",
         config_group="baseline_top50", overall_mean_score_percent=90.88, selection_key="weekly-locomo-refined-full-v1",
         is_complete=True, commit="ed2677c270ef", report_html="2026-12-12/baseline/daily_eval_report.html"),
    dict(run_date="2026-12-12", week="2026-W50", subject_id="agent_memory", subject_name="Agent Memory",
         config_group="infer_false_keyword_top50", overall_mean_score_percent=77.93, selection_key="weekly-locomo-refined-full-v1",
         is_complete=True, commit="ed2677c270ef", report_html="2026-12-12/infer/daily_eval_report.html"),
    dict(run_date="2026-12-21", week="2026-W52", subject_id="agent_memory", subject_name="Agent Memory",
         config_group="baseline_top50", overall_mean_score_percent=93.56, selection_key="weekly-locomo-refined-full-v1",
         is_complete=True, commit="de03b12ed6eb", report_html="2026-12-21/baseline/daily_eval_report.html"),
    dict(run_date="2026-12-21", week="2026-W52", subject_id="agent_memory", subject_name="Agent Memory",
         config_group="infer_false_keyword_top50", overall_mean_score_percent=80.68, selection_key="weekly-locomo-refined-full-v1",
         is_complete=True, commit="de03b12ed6eb", report_html="2026-12-21/infer/daily_eval_report.html"),
    dict(run_date="", week="2026-W51", subject_id="agent_memory", subject_name="Agent Memory",
         config_group="baseline_top50", overall_mean_score_percent=91.50, selection_key="weekly-locomo-refined-full-v1",
         is_complete=True, commit="fallback0000", report_html="2026-12-19/baseline/daily_eval_report.html"),
]
print(render_daily_trend_html({"period": "weekly", "primary_rows": rows, "archived_rows": []}))
`], {cwd: root, env: {...process.env, PYTHONPATH: root}, encoding: "utf8"});
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1440, height: 900}});
  await page.setContent(html, {waitUntil: "domcontentloaded"});
  await page.evaluate(() => document.fonts.ready);
  const svgText = await page.locator("#trend-svg").textContent();
  assert.match(svgText, /2026-12-12/, `expected run_date tick 2026-12-12 in ${svgText}`);
  assert.match(svgText, /2026-12-21/, `expected run_date tick 2026-12-21 in ${svgText}`);
  assert.match(svgText, /2026-12-14/, `expected ISO-week fallback Monday 2026-12-14 for 2026-W51 in ${svgText}`);
  assert.doesNotMatch(svgText, /2026-W\d{2}/, `raw ISO week code must not appear on x-axis: ${svgText}`);
  assert.equal(await page.locator('[data-period="2026-W50"]').count(), 2);
  assert.equal(await page.locator('[data-period="2026-W52"]').count(), 2);
  await page.locator('[data-period="2026-W52"]').first().hover();
  assert.match(await page.locator("#chart-popover").textContent(), /同期其他配置/);
});
