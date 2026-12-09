// Run with the local workbench online and Playwright available to Node.
const assert = require("node:assert/strict");
const test = require("node:test");
const { chromium } = require("playwright");

test("the library selects features and plugins, wires show dependencies, and the inspector scopes its parameters", async t => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(7000);
  await page.goto((process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744") + "/#/profile-new?subject=agent_memory");
  const library = page.locator(".flow-library");
  const inspector = page.locator(".flow-inspector");
  await page.locator('[data-locate="pack:query_rewrite"]').click();
  const choice = library.locator('[data-plan="pack-query_rewrite"]');
  await choice.selectOption("on");
  const feature = page.locator('.flow-card[data-node="pack:query_rewrite"]');
  await feature.click();
  assert.equal(await inspector.locator("header code").innerText(), "query_rewrite");
  assert.ok(await page.locator('.flow-wires [data-peer="query_parser.default"]').count());
  await choice.selectOption("off");
  await feature.waitFor({state: "detached"});
  await library.getByRole("searchbox").fill("team_llm");
  await library.locator('[data-impl="team_llm"]').click();
  const language = inspector.locator('[data-field="extractor.default.params.extractor_language"]');
  await language.waitFor();
  await language.selectOption("en");
  assert.equal(await inspector.locator('[data-field="extractor.default.params.schema_validation_attempts"]').count(), 0);
  assert.equal(await inspector.locator('[data-field="extractor.default.target"], [data-related], [data-plan^="pack-"]').count(), 0);
  await library.getByRole("searchbox").fill("extractor.default");
  await library.locator('[data-unit="extractor.default"][data-impl="llm"]').click();
  assert.equal(await language.count(), 0);
  const response = page.waitForResponse(r => r.url().endsWith("/api/system-profiles/text"));
  await page.getByRole("button", {name: "查看纯文本", exact: true}).click();
  const exported = await (await response).json();
  assert.equal(exported.profile?.native_config.extractor.default.target, "llm", JSON.stringify(exported.error));
  assert.notEqual(exported.profile.native_config.extractor.default.params.extractor_language, "en");
  await page.getByRole("dialog").getByRole("button", {name: "关闭", exact: true}).click();
  await page.locator('.flow-card[data-node="llm.default"]').click();
  const preset = inspector.locator('[data-plan="model"]');
  await preset.selectOption({index: 1});
  assert.deepEqual(await inspector.locator(".plan-roles dt").allTextContents(), ["写入 LLM", "问答 LLM", "判分 LLM"]);
  await page.locator('.flow-card[data-node="embedder.default"]').click();
  assert.deepEqual(await inspector.locator(".plan-roles dt").allTextContents(), ["Embedding"]);
});

test("changing the vector store updates native fields and the exported instance", async (t) => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const origin = process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744";
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  await page.goto(origin + "/#/profile-new?subject=agent_memory");
  await page.locator('.flow-card[data-node="vector_store.default"]').click();
  const inspector = page.locator(".flow-inspector");
  const library = page.locator(".flow-library");
  await library.getByRole("searchbox").fill("vector_store.default");
  const impl = name => library.locator(`[data-unit="vector_store.default"][data-impl="${name}"]`);
  await inspector.getByLabel("uri", {exact: true}).waitFor();
  await impl("pgvector").click();
  const dsn = inspector.getByLabel("dsn", {exact: true});
  await dsn.waitFor();
  assert.equal(await dsn.inputValue(), "${MINI8_POSTGRES_DSN}");
  assert.equal(await inspector.getByLabel("uri", {exact: true}).count(), 0);
  assert.equal(await inspector.getByLabel("一致性级别", {exact: true}).count(), 0);
  await dsn.fill("${TEST_VECTOR_DSN}");
  const response = page.waitForResponse(r => r.url().endsWith("/api/system-profiles/text"));
  await page.getByRole("button", {name: "查看纯文本", exact: true}).click();
  const {profile} = await (await response).json();
  const stores = profile.native_config.vector_store;
  assert.equal(stores.default.target, "pgvector");
  assert.equal(stores.default.params.dsn, "${TEST_VECTOR_DSN}");
  assert.ok(!("uri" in stores.default.params) && !("consistency_level" in stores.default.params));
  assert.equal(stores.schema_entities.target, "milvus");
  await page.getByRole("dialog").getByRole("button", {name: "关闭", exact: true}).click();
  await library.getByRole("button", {name: "恢复默认实现"}).click();
  await inspector.getByLabel("uri", {exact: true}).waitFor();
  assert.equal(await impl("milvus").getAttribute("aria-pressed"), "true");
  assert.equal(await dsn.count(), 0);
  assert.equal(await inspector.getByLabel("创建向量扩展", {exact: true}).count(), 0);
  const alternative = page.locator('.flow-library [data-unit="vector_store.default"][data-impl="opengauss"]');
  await alternative.evaluate(el => {
    for (let parent = el.parentElement; parent; parent = parent.parentElement)
      if (parent.tagName === "DETAILS") parent.open = true;
  });
  await alternative.click();
  await dsn.waitFor();
  assert.equal(await dsn.inputValue(), "${MINI8_OPENGAUSS_DSN}");
  assert.equal(await inspector.getByLabel("一致性级别", {exact: true}).count(), 0);
});

test("native boolean parameters use an inline switch and export a YAML boolean", async t => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(7000);
  await page.goto((process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744") + "/#/profile-new?subject=agent_memory");
  const shelf = page.locator(".flow-library");
  await shelf.getByRole("searchbox").fill("kv_store.default");
  await shelf.locator('[data-unit="kv_store.default"][data-impl="postgres"]').click();
  const toggle = page.locator(".flow-inspector").getByRole("switch", {name: "ssl_verify", exact: true});
  await toggle.waitFor();
  const label = toggle.locator("xpath=ancestor::label");
  const name = await label.locator("strong").boundingBox();
  const track = await label.locator(".memory-switch").boundingBox();
  assert.ok(Math.abs(track.y + track.height / 2 - name.y - name.height / 2) <= 2);
  assert.ok(track.x >= name.x + name.width - 1 && track.x - name.x - name.width <= 8);
  assert.equal(await toggle.isChecked(), true);
  await toggle.focus();
  await toggle.press("Space");
  assert.equal(await toggle.isChecked(), false);
  const response = page.waitForResponse(r => r.url().endsWith("/api/system-profiles/text"));
  await page.getByRole("button", {name: "查看纯文本", exact: true}).click();
  const {profile} = await (await response).json();
  assert.equal(profile.native_config.kv_store.default.params.ssl_verify, false);
});

test("engine fields follow the chosen engine and access mode", async t => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.goto((process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744") + "/#/profile-new?subject=agent_memory");
  const shelf = page.locator(".flow-library");
  await shelf.getByRole("searchbox").fill("engine.default");
  const engine = impl => shelf.locator(`[data-unit="engine"][data-impl="${impl}"]`);
  const inspector = page.locator(".flow-inspector");
  await engine("cloud").click();
  const cloud = inspector.locator('[data-field="engine.default.params.message_type_key"]');
  await cloud.fill("custom_type");
  await engine("in_memory").click();
  assert.equal(await cloud.count(), 0);
  const mode = inspector.locator('[data-plan="access_mode"]');
  await mode.selectOption("mcp");
  const transport = inspector.locator('[data-field="globals.evaluation_mcp_transport"]');
  await transport.selectOption("stdio");
  await mode.selectOption("sdk");
  assert.equal(await transport.count(), 0);
});

test("LLM preset is required in the canvas for every subject", async (t) => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const origin = process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744";
  for (const [subject, required] of [["agent_memory", 5], ["resurface", 5], ["mnemotree", 2]]) {
    const page = await browser.newPage();
    page.setDefaultTimeout(10000);
    await page.goto(new URL("/#/profile-new?subject=" + subject, origin).href);
    const errors = page.locator("#plan-errors");
    const locate = errors.locator('[data-locate="llm.default"]');
    await locate.click();
    assert.equal(await errors.getByRole("button").count(), required);
    const select = page.getByRole("combobox", {name: /模型预设（必选）/});
    assert.equal(await select.inputValue(), "");
    const preset = await select.locator("option").nth(1).getAttribute("value");
    await select.selectOption(preset);
    await locate.waitFor({state: "hidden"});
    assert.ok((await page.locator(".plan-roles dd").count()) > 0);
    await select.selectOption("");
    await locate.waitFor();
    if (subject === "mnemotree") {
      await errors.locator('[data-locate="name"]').click();
      await page.getByRole("textbox", {name: "方案名称"}).fill("必选模型验证");
      await page.getByRole("button", {name: "完成", exact: true}).click();
      const submitted = [];
      await page.route("**/api/system-profiles", route => {
        submitted.push(route.request().postDataJSON());
        return route.fulfill({status: 400, json: {error: "测试拦截提交"}});
      });
      await page.locator("#save-profile").click();
      assert.deepEqual(submitted, []);
      await select.selectOption(preset);
      await page.locator("#save-profile").click();
      await errors.getByText("测试拦截提交").waitFor();
      assert.equal(submitted[0].preferred_model_profile_id, preset);
    }
    await page.close();
  }
});

test("an imported plan updates the canvas and exports its native configuration", async (t) => {
  const browser = await chromium.launch({ channel: "chrome" });
  t.after(() => browser.close());
  const page = await browser.newPage();
  const origin = process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744";
  await page.goto(new URL("/#/profile-new?subject=agent_memory", origin).href);
  await page.getByRole("button", {name: "功能清单", exact: true}).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("searchbox").fill("include_archived");
  await dialog.getByRole("button", {name: "时序检索", exact: true}).click();
  assert.equal(await page.locator(".flow-inspector h3").innerText(), "时序检索");
  page.setDefaultTimeout(10000);
  const open = page.getByRole("button", {name: "查看纯文本", exact: true});
  await open.click();
  const box = dialog.getByRole("textbox", {name: "原生 YAML", exact: true});
  const plan = [
    "chunker:", "  default:", "    target: recursive",
    "llm:", "  research: {target: openai}", "  review: {target: openai}",
    "extractor:", "  notes:", "    target: llm", "    params: {llm: research}",
  ].join("\n");
  const apply = dialog.getByRole("button", {name: "载入画布"});
  await box.fill(plan + "\nchunker: {}");
  await apply.click();
  await dialog.getByRole("alert").filter({hasText: "重复"}).waitFor();
  await box.fill(plan);
  await apply.click();
  await dialog.waitFor({state: "hidden"});
  await page.locator('.flow-card[data-node="extractor.notes"]').click();
  const reference = page.locator(".flow-inspector").getByLabel("llm", {exact:true});
  const edgeTo = id => page.locator(`.flow-wires [data-from="extractor.notes"][data-to="${id}"]`);
  await edgeTo("llm.research").waitFor({state:"attached"});
  await reference.fill("review");
  await reference.press("Tab");
  await edgeTo("llm.review").waitFor({state:"attached"});
  assert.equal(await edgeTo("llm.research").count(), 0);
  const missingModel = page.locator('[data-locate="llm.default"]');
  await missingModel.click();
  const choose = page.locator('select[data-plan="model"]');
  assert.equal(await choose.inputValue(), "");
  const preset = await choose.locator("option").nth(1).getAttribute("value");
  await choose.selectOption(preset);
  await open.click();
  await page.waitForFunction(() => document.querySelector("dialog textarea")?.value.includes("recursive"));
  assert.match(await box.inputValue(), /chunker:\n +default:\n +target: recursive/);
  await apply.click();
  await dialog.waitFor({state: "hidden"});
  await page.locator('.flow-card[data-node="llm.default"]').click();
  assert.equal(await choose.inputValue(), preset);
});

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
