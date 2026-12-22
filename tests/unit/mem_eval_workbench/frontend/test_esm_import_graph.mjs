import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const FRONTEND_ROOT = path.resolve(__dirname, "../../../../mem_eval_workbench/frontend");
const MAX_JS_LINES = 450;
const MAX_CSS_LINES = 400;

function walkFiles(dir) {
  const results = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) results.push(...walkFiles(full));
    else results.push(full);
  }
  return results.sort();
}

function parseModuleSpecifiers(source) {
  const stripped = source
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/(^|[^:\\])\/\/[^\n]*/g, "$1");
  const specs = [];
  const staticRe = /(?:import|export)\s+(?:[^"'`]*?\s+from\s+)?["']([^"']+)["']/g;
  let match;
  while ((match = staticRe.exec(stripped)) !== null) {
    specs.push(match[1]);
  }
  const dynamicRe = /import\(\s*["']([^"']+)["']\s*\)/g;
  while ((match = dynamicRe.exec(stripped)) !== null) {
    specs.push(match[1]);
  }
  return specs;
}

test("all static ES Module imports resolve to existing files and contain zero cycles", () => {
  const allFiles = walkFiles(FRONTEND_ROOT);
  const jsFiles = allFiles.filter((f) => /\.(js|mjs|cjs)$/.test(f));
  assert.ok(jsFiles.length >= 20, `Expected modular frontend files, found ${jsFiles.length}`);

  const graph = new Map();
  const broken = [];
  for (const file of jsFiles) {
    const content = fs.readFileSync(file, "utf8");
    const deps = [];
    for (const spec of parseModuleSpecifiers(content)) {
      if (!spec.startsWith(".")) {
        broken.push(`${path.relative(FRONTEND_ROOT, file)} -> non-relative import "${spec}"`);
        continue;
      }
      const target = path.resolve(path.dirname(file), spec);
      const layer = file => path.relative(FRONTEND_ROOT, file).split(path.sep)[1];
      const levels = { core: 0, components: 1, pages: 2 };
      if (levels[layer(file)] < levels[layer(target)]) {
        broken.push(`${path.basename(file)} -> reverse import "${spec}"`);
      }
      if (!fs.existsSync(target)) {
        broken.push(`${path.relative(FRONTEND_ROOT, file)} -> missing "${spec}"`);
      } else {
        deps.push(target);
      }
    }
    graph.set(file, deps);
  }
  assert.deepEqual(broken, [], `Broken ESM imports detected:\n${broken.join("\n")}`);

  const state = new Map(); // 0=unvisited, 1=visiting, 2=done
  const cycles = [];
  function dfs(node, stack) {
    state.set(node, 1);
    for (const next of graph.get(node) || []) {
      const st = state.get(next) || 0;
      if (st === 1) {
        const idx = stack.indexOf(next);
        cycles.push([...stack.slice(idx), next].map((p) => path.relative(FRONTEND_ROOT, p)).join(" -> "));
      } else if (st === 0) {
        dfs(next, [...stack, next]);
      }
    }
    state.set(node, 2);
  }
  for (const node of graph.keys()) {
    if (!state.get(node)) dfs(node, [node]);
  }
  assert.deepEqual(cycles, [], `Circular ESM dependencies detected:\n${cycles.join("\n")}`);

  const exportMap = new Map();
  for (const file of jsFiles) {
    const code = fs.readFileSync(file, "utf8");
    const names = new Set();
    for (const m of code.matchAll(/export\s+(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z_$][\w$]*)/g)) {
      names.add(m[1]);
    }
    for (const m of code.matchAll(/export\s*\{([^}]+)\}/g)) {
      for (const part of m[1].split(",")) {
        const cleaned = part.trim();
        if (!cleaned) continue;
        const asParts = cleaned.split(/\s+as\s+/);
        names.add((asParts[1] || asParts[0]).trim());
      }
    }
    exportMap.set(file, names);
  }
  const missingSymbols = [];
  for (const file of jsFiles) {
    const stripped = fs.readFileSync(file, "utf8")
      .replace(/\/\*[\s\S]*?\*\//g, "")
      .replace(/(^|[^:\\])\/\/[^\n]*/g, "$1");
    for (const m of stripped.matchAll(/import\s*\{([^}]+)\}\s*from\s*["']([^"']+)["']/g)) {
      const target = path.resolve(path.dirname(file), m[2]);
      const exported = exportMap.get(target);
      if (!exported) continue;
      for (const part of m[1].split(",")) {
        const cleaned = part.trim();
        if (!cleaned) continue;
        const orig = cleaned.split(/\s+as\s+/)[0].trim();
        if (!exported.has(orig)) {
          missingSymbols.push(`${path.relative(FRONTEND_ROOT, file)} imports missing "${orig}" from ${m[2]}`);
        }
      }
    }
  }
  assert.deepEqual(missingSymbols, [], `Missing ESM named exports:\n${missingSymbols.join("\n")}`);
});

test("all frontend JS and CSS files respect strict line count limits", () => {
  const allFiles = walkFiles(FRONTEND_ROOT);
  const violations = [];
  for (const file of allFiles) {
    const lineCount = fs.readFileSync(file, "utf8").split(/\r?\n/).length;
    if (/\.(js|mjs|cjs)$/.test(file) && lineCount > MAX_JS_LINES) {
      violations.push(`${path.relative(FRONTEND_ROOT, file)}: ${lineCount} lines (limit ${MAX_JS_LINES})`);
    }
    if (/\.css$/.test(file) && lineCount > MAX_CSS_LINES) {
      violations.push(`${path.relative(FRONTEND_ROOT, file)}: ${lineCount} lines (limit ${MAX_CSS_LINES})`);
    }
  }
  assert.deepEqual(violations, [], `File size cap violations:\n${violations.join("\n")}`);
});

test("HTML entrypoints have zero inline scripts, valid local asset links, and no hardcoded prod IPs", () => {
  const htmlFiles = walkFiles(FRONTEND_ROOT).filter((f) => f.endsWith(".html"));
  assert.equal(htmlFiles.length, 2, "Expected root index.html and explorer/index.html");

  for (const htmlFile of htmlFiles) {
    const html = fs.readFileSync(htmlFile, "utf8");
    const scriptTags = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)];
    assert.ok(scriptTags.length >= 1, `${htmlFile} must load module script`);
    for (const [, attrs, body] of scriptTags) {
      assert.match(attrs, /\btype=["']module["']/i, `${htmlFile} script must be type="module"`);
      assert.match(attrs, /\bsrc=["'][^"']+["']/i, `${htmlFile} script must have external src`);
      assert.equal(body.trim(), "", `${htmlFile} must not contain inline script bodies`);
    }

    const assetRefs = [...html.matchAll(/(?:href|src)=["'](\/(?:static|explorer)\/[^"']+)["']/gi)].map((m) => m[1]);
    for (const ref of assetRefs) {
      const rel = ref.startsWith("/static/") ? ref.slice("/static/".length) : ref.slice(1);
      const diskPath = path.join(FRONTEND_ROOT, rel);
      assert.ok(fs.existsSync(diskPath), `${htmlFile} references missing asset ${ref} -> ${diskPath}`);
    }
  }

  const indexHtml = fs.readFileSync(path.join(FRONTEND_ROOT, "index.html"), "utf8");
  for (const mod of ["/static/js/pages/daily-overview.js", "/static/js/components/trend-frame.js"]) {
    assert.ok(
      indexHtml.includes(`rel="modulepreload" href="${mod}"`),
      `index.html must preload ${mod} so #/daily avoids an extra dynamic-import RTT`,
    );
  }

  const forbiddenIps = ["113.46.219.251", "113.47.11.30"];
  for (const file of walkFiles(FRONTEND_ROOT)) {
    if (!/\.(js|mjs|cjs|css|html)$/.test(file)) continue;
    const text = fs.readFileSync(file, "utf8");
    for (const ip of forbiddenIps) {
      assert.equal(text.includes(ip), false, `Forbidden hardcoded IP ${ip} found in ${file}`);
    }
  }
});

test("profiles-models.js uses memory_llm role key consistently without construction_llm mismatches", () => {
  const file = path.join(FRONTEND_ROOT, "js/pages/profiles-models.js");
  const source = fs.readFileSync(file, "utf8");
  assert.ok(source.includes("memory_llm"), "profiles-models.js must reference roles.memory_llm");
  assert.equal(
    source.includes("construction_llm"),
    false,
    "profiles-models.js must not use legacy construction_llm key",
  );
});

test("all 5 frontend fetch wrappers unwrap structured FastAPI error envelopes via extractErrorMessage", () => {
  const wrappers = [
    "js/core/api.js",
    "js/pages/inspector-diag.js",
    "js/pages/inspector-page.js",
    "explorer/js/api.js",
    "explorer/js/inspect.js",
  ];
  for (const rel of wrappers) {
    const source = fs.readFileSync(path.join(FRONTEND_ROOT, rel), "utf8");
    assert.ok(source.includes("extractErrorMessage("), `${rel} must unwrap error payloads via extractErrorMessage`);
  }
});

test("tasks-create.js declares selectedProfiles before mountSampleEditor to avoid TDZ ReferenceError", () => {
  const source = fs.readFileSync(path.join(FRONTEND_ROOT, "js/pages/tasks-create.js"), "utf8");
  const declIdx = source.indexOf("const selectedProfiles");
  const mountIdx = source.indexOf("mountSampleEditor(");
  assert.ok(declIdx >= 0 && mountIdx >= 0, "tasks-create.js must define selectedProfiles and call mountSampleEditor");
  assert.ok(
    declIdx < mountIdx,
    "selectedProfiles must be initialized before mountSampleEditor synchronously invokes onChange/updateSummaryBar",
  );
});

test("main.js idle prefetch covers every lazily imported page module and only existing files", () => {
  const source = fs.readFileSync(path.join(FRONTEND_ROOT, "js/main.js"), "utf8");
  const block = source.match(/PREFETCH_MODULES = \[([\s\S]*?)\]/);
  assert.ok(block, "main.js must declare PREFETCH_MODULES");
  const prefetched = new Set([...block[1].matchAll(/["']([^"']+)["']/g)].map((m) => m[1]));
  const lazyPages = new Set([...source.matchAll(/import\(\s*["'](\.\/pages\/[^"']+)["']\s*\)/g)].map((m) => m[1]));
  for (const rel of prefetched) {
    assert.ok(fs.existsSync(path.join(FRONTEND_ROOT, "js", rel)), `prefetch target missing: ${rel}`);
  }
  for (const rel of lazyPages) {
    assert.ok(prefetched.has(rel), `lazy page ${rel} is not prefetched on idle`);
  }
});

test("memory inspector polls running tasks and stops the timer on route cleanup", () => {
  const page = fs.readFileSync(path.join(FRONTEND_ROOT, "js/pages/inspector-page.js"), "utf8");
  assert.ok(page.includes("refreshLiveIndex(ctx, taskId)"), "running tasks must refresh the live index");
  assert.ok(page.includes("document.hidden"), "live polling must pause while the tab is hidden");
  const cleanupIdx = page.indexOf("state.activeInspectorCleanup");
  assert.ok(cleanupIdx >= 0 && page.indexOf("clearTimeout(liveTimer)", cleanupIdx) > cleanupIdx, "cleanup must clear the live timer");
});
