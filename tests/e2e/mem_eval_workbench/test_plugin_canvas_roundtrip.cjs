// Run with the local workbench online and Playwright available to Node.
const assert = require("node:assert/strict");
const test = require("node:test");
const { chromium } = require("playwright");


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

test("SDK assembly follows the exported YAML and blocks saving a missing dependency", async t => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(6000);
  await page.goto((process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744") + "/#/profile-new?subject=agent_memory");
  const card = id => page.locator(`.flow-card[data-node="${id}"]`);
  await card("engine").waitFor();
  for (const id of ["ingestor.default", "normalizer.default", "abstractor.default", "domain", "lifecycle",
    "scheduler.default", "discloser.default", "recaller.keyword", "recaller.vector"])
    assert.equal(await card(id).count(), 1, id);
  assert.equal(await card("recaller.vector").locator(".flow-orphan").count(), 0);
  await page.locator('[data-action="overview"]').click();
  for (const [source, kind] of [["constructor.default","write"], ["recaller.keyword","read"]]) {
    const wire = page.locator(`.flow-wires path.${kind}[data-from="${source}"][data-to="fulltext_store.default"]`);
    assert.equal(await wire.count(), 1, source);
  }
  await card("ingestor.default").click();
  await page.locator('[data-action="remove"]').click();
  assert.match(await page.locator(".flow-missing").innerText(), /ingestor\.default/);
  assert.equal(await page.locator("#save-profile").isDisabled(), true);
  await page.locator('[data-action="complete"]').click();
  async function inspectStore(source, dest) {
    await card(source).click();
    assert.equal(await page.locator(`.flow-wires [data-peer="${dest}"]`).count(), 1, source + " → " + dest);
  }
  async function exported() {
    const response = page.waitForResponse(r => r.url().endsWith("/api/system-profiles/text"));
    await page.getByRole("button", {name: "查看纯文本", exact: true}).click();
    const {profile} = await (await response).json();
    await page.getByRole("dialog").getByRole("button", {name: "关闭", exact: true}).click();
    return profile.native_config;
  }
  async function choosePack(id, value) {
    await page.locator("[data-features]").evaluate(d => d.open = true);
    const response = page.waitForResponse(r => r.url().endsWith("/api/canonical-profile/resolve"));
    await page.locator(`[data-plan="pack-${id}"]`).selectOption(value);
    await response;
    await page.waitForFunction(() => !document.querySelector("#cp-canvas-host").inert);
  }
  await inspectStore("constructor.default", "fulltext_store.default");
  await inspectStore("recaller.keyword", "fulltext_store.default");
  await inspectStore("recaller.vector", "vector_store.default");
  await page.locator('[data-action="remove"]').click();
  assert.match(await page.locator(".flow-missing").innerText(), /向量召回/);
  assert.equal(await page.locator("#save-profile").isDisabled(), true);
  await page.locator('[data-action="complete"]').click();
  assert.equal(await page.locator("#save-profile").isEnabled(), true);
  assert.equal((await exported()).globals.vector_enabled, true);
  await choosePack("hybrid_recall", "off");
  assert.equal(await card("recaller.vector").count(), 0);
  assert.equal((await exported()).globals.vector_enabled, false);
  await inspectStore("constructor.default", "vector_store.default");
  await choosePack("hybrid_recall", "on");
  await inspectStore("domain", "recaller.vector");
  assert.equal((await exported()).globals.vector_enabled, true);
});

test("conditional SDK routes match the native YAML after a round trip", async t => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const cases = [
    ["graph", "graph_enabled", ["recaller.graph", "graph_store.default"]],
    ["layered_index", "layers_index_enabled", ["recaller.keyword_l0", "recaller.vector_l1", "fulltext_store.layers_l0"]],
    ["schema_temporal", "schema_temporal_enabled", ["temporal", "vector_store.schema_entities"]],
    ["document", "write_document", ["recaller.shadow", "shadow_index.default"]],
    ["privacy", "privacy_enabled", ["privacy_store.private", "cryptography.privacy", "key_provider.privacy"]],
    ["experience", "evaluation_experience_workflow", ["appraiser.experience", "curator.experience", "abstractor.skill"]],
    ["video", "evaluation_video_workflow", ["retriever.multimodal", "asr.video", "llm.video_vision"]],
    ["hierarchy", "policies", ["hierarchy"]],
  ];
  for (const [feature, flag, units] of cases) await t.test(feature, async () => {
    const page = await browser.newPage();
    try {
      page.setDefaultTimeout(8000);
      await page.goto((process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744") + "/#/profile-new?subject=agent_memory");
      const card = id => page.locator(`.flow-card[data-node="${id}"]`);
      await card("engine").waitFor();
      async function toggle(on) {
        if (["layered_index", "schema_temporal"].includes(feature)) {
          await page.locator("[data-features]").evaluate(el => el.open = true);
          await page.locator(`[data-plan="pack-${feature}"]`).selectOption(on ? "on" : "off");
        } else if (feature === "graph") {
          await card("globals").click();
          const box = page.locator('[data-field="globals.graph_enabled"]');
          await box.evaluate(el => { for (let p = el.parentElement; p; p = p.parentElement) if (p.tagName === "DETAILS") p.open = true; });
          await box.setChecked(on);
        } else if (on) {
          await page.locator(".flow-library").getByRole("searchbox").fill(feature);
          await page.locator(`.flow-library [data-unit="${feature}"]`).click();
        } else {
          await card(feature).click();
          await page.getByRole("button", {name:"关闭功能", exact:true}).click();
        }
        await page.waitForFunction(() => !document.querySelector("#cp-canvas-host").inert);
      }
      async function topology() {
        await page.locator('[data-action="all"]').click();
        return page.evaluate(() => ({
          nodes:[...document.querySelectorAll(".flow-card")].map(n => n.dataset.node).sort(),
          edges:[...document.querySelectorAll(".flow-wires [data-from]")].map(e => e.dataset.from + " → " + e.dataset.to).sort(),
        }));
      }
      async function preview() {
        const response = page.waitForResponse(r => r.url().endsWith("/api/system-profiles/text"));
        await page.locator("#profile-text").click();
        const result = await (await response).json();
        assert.ok(result.profile, result.error);
        return result.profile.native_config;
      }
      await toggle(true);
      const before = await topology();
      for (const id of units) assert.ok(before.nodes.includes(id), id);
      const native = await preview();
      const enabled = doc => flag === "policies" ? String(doc.globals.policies["hierarchy.enabled"]) === "true" : doc.globals[flag] === true;
      assert.equal(enabled(native), true, flag);
      if (feature === "document") {
        assert.equal(native.constructor.default.target, "document");
        assert.equal(before.nodes.includes("recaller.keyword"), false);
      }
      await page.getByRole("button", {name:"载入画布"}).click();
      await page.getByRole("dialog").waitFor({state:"hidden"});
      assert.deepEqual(await topology(), before);
      if (feature === "graph" || feature === "document") {
        await card(feature === "graph" ? "recaller.graph" : "document").click();
        await page.locator('[data-action="remove"]').click();
        assert.equal(await page.locator("#save-profile").isDisabled(), true);
        if (feature === "document") await page.locator('[data-action="complete"]').click();
      }
      await toggle(false);
      assert.equal(await page.locator("#save-profile").isDisabled(), false);
      assert.equal(enabled(await preview()), false, flag);
      for (const id of units) assert.equal(await card(id).count(), 0, id);
    } finally { await page.close(); }
  });
});

test("a named vector recaller can read a different store from the writer", async t => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.goto((process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744") + "/#/profile-new?subject=agent_memory");
  await page.locator('.flow-card[data-node="engine"]').waitFor();
  const response = page.waitForResponse(r => r.url().endsWith("/api/system-profiles/text"));
  await page.locator("#profile-text").click();
  const {profile} = await (await response).json();
  const native = profile.native_config;
  native.store_manager = {default:{target:"composite", params:{domain_stores:{default:{vector_recaller:"archive"}}}}};
  native.recaller.archive = {target:"vector", params:{vector_store:"archive"}};
  native.vector_store.archive = structuredClone(native.vector_store.default);
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("textbox", {name:"原生 YAML"}).fill(JSON.stringify(native));
  await dialog.getByRole("button", {name:"载入画布"}).click();
  await dialog.waitFor({state:"hidden"});
  await page.locator('[data-action="all"]').click();
  const wire = (src,dst) => page.locator(`.flow-wires [data-from="${src}"][data-to="${dst}"]`);
  assert.equal(await wire("domain","recaller.archive").count(), 1);
  assert.equal(await wire("recaller.archive","vector_store.archive").count(), 1);
  assert.equal(await wire("constructor.default","vector_store.default").count(), 1);
  assert.equal(await page.locator('[data-node="recaller.vector"]').count(), 0);
  await page.locator("[data-features]").evaluate(el => el.open = true);
  await page.locator('[data-plan="pack-hybrid_recall"]').selectOption("off");
  await page.locator('[data-node="recaller.archive"]').waitFor({state:"detached"});
  assert.equal(await page.locator('[data-node="vector_store.archive"]').count(), 0);
});
