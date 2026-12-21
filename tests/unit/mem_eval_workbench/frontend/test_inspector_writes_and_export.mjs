import assert from "node:assert/strict";
import test from "node:test";
import { inspectorShellHtml, syncExportMenu } from "../../../../mem_eval_workbench/frontend/js/pages/inspector-shell.js";

function makeLink() {
  const attrs = new Map();
  const classes = new Set();
  return {
    _href: "",
    set href(v) {
      this._href = String(v);
      attrs.set("href", this._href);
    },
    get href() {
      return this._href;
    },
    setAttribute(k, v) {
      attrs.set(k, String(v));
    },
    getAttribute(k) {
      return attrs.has(k) ? attrs.get(k) : null;
    },
    removeAttribute(k) {
      attrs.delete(k);
      if (k === "href") this._href = "";
    },
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      contains(c) { return classes.has(c); },
    },
  };
}

test("inspectorShellHtml renders writes tab and topbar export dropdown", () => {
  const html = inspectorShellHtml("task123", 3);
  assert.match(html, /id="mi-tab-writes"[^>]*data-mi-tab="writes"/);
  assert.match(html, /id="mi-export-menu"/);
  assert.match(html, /id="mi-export-sample"/);
  assert.match(html, /id="mi-export-task"/);
});

test("syncExportMenu updates sample/task export URLs and hides in MCP mode", () => {
  const exportMenu = { hidden: true, open: true };
  const exportSample = makeLink();
  const exportTask = makeLink();
  const dom = { taskSel: { value: "mcp" }, exportMenu, exportSample, exportTask };
  const st = { activeStoreId: "a".repeat(64) };

  syncExportMenu({ dom, st });
  assert.equal(exportMenu.hidden, true);
  assert.equal(exportMenu.open, false);

  dom.taskSel.value = "task-abc";
  syncExportMenu({ dom, st });
  assert.equal(exportMenu.hidden, false);
  assert.equal(exportTask.href, "/api/explorer/task-abc/export.json");
  assert.equal(exportSample.href, `/api/explorer/task-abc/stores/${"a".repeat(64)}/export.json`);
  assert.equal(exportSample.getAttribute("aria-disabled"), null);
  assert.equal(exportSample.classList.contains("is-disabled"), false);

  st.activeStoreId = "";
  syncExportMenu({ dom, st });
  assert.equal(exportMenu.hidden, false);
  assert.equal(exportSample.getAttribute("href"), null);
  assert.equal(exportSample.getAttribute("aria-disabled"), "true");
  assert.equal(exportSample.classList.contains("is-disabled"), true);
});
