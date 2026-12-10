// Execution environments, backend images, cache management & ops page (#/environments).
import { api } from "../core/api.js";
import { readViewCache, writeViewCache } from "../core/cache.js";
import { cacheSwitch, header, notify } from "../core/dom.js";
import { cacheHelp, cacheLabels, cacheSize, escapeHTML } from "../core/format.js";
import { getMain, state } from "../core/state.js";
import { mountEnvironmentOpsPanels } from "./ops-page.js";

function renderEnvTables(catalog) {
  const pythons = Object.values(catalog.python_envs)
    .map((p) => {
      const verTxt = p.installed ? p.version || "已就绪" : p.optional ? "—" : "未读取";
      const badgeCls = p.installed ? "succeeded" : "";
      const badgeTxt = p.installed ? "已安装" : p.optional ? "复用日评" : "未安装";
      const badgeTitle = p.optional && !p.installed ? ' title="默认复用日评环境（可选独立安装）"' : "";
      return `<tr><th scope="row" class="col-fit">${escapeHTML(p.name)}</th><td class="col-fit">${escapeHTML(verTxt)}</td><td><code>${escapeHTML(p.executable)}</code></td><td class="col-fit col-actions"><span class="badge ${badgeCls}"${badgeTitle}>${badgeTxt}</span></td></tr>`;
    })
    .join("");
  const dockerBackends = Object.entries(catalog.backends).filter(([, b]) => b.components.length);
  const sharedComponents = dockerBackends[0]?.[1]?.components || [];
  const backendTagsHtml = dockerBackends
    .map(([id, b]) => {
      const readyTxt = b.local_ready === true ? "已就绪" : b.local_ready === false ? "未拉取" : "状态未知";
      const readyCls = b.local_ready === true ? "succeeded" : b.local_ready === false ? "failed" : "";
      return `<span class="env-image-pill"><code>${escapeHTML(id)}</code>${dockerBackends.length > 1 && id.includes(":v2") ? '<span class="source-tag routine">推荐</span>' : ""}<span class="badge ${readyCls}">${readyTxt}</span></span>`;
    })
    .join("");
  const backendsHtml = dockerBackends.length
    ? `<div class="rowhead"><h2>检索后端镜像</h2></div>
       <div class="env-image-tags">${backendTagsHtml}</div>
       <div class="tablewrap"><table><thead><tr><th class="col-fit">组件</th><th class="col-fit">镜像版本</th><th>基础镜像</th></tr></thead><tbody>
       ${sharedComponents.map((c) => `<tr><th scope="row" class="col-fit">${escapeHTML(c.name)}</th><td class="col-fit">${escapeHTML(c.version)}</td><td><code>${escapeHTML(c.image)}</code></td></tr>`).join("")}</tbody></table></div>`
    : "";
  return { pythons, backendsHtml };
}

export async function environmentPage(gen) {
  const main = getMain();
  const catalog = state.settings.environments;
  const { pythons, backendsHtml } = renderEnvTables(catalog);
  const nodeHost = catalog.hostname || catalog.machines?.[0] || "localhost";
  const regHosts = (catalog.machines || []).join(" · ");

  main.innerHTML =
    header("环境管理", "查看当前执行节点、本地评测依赖与检索后端镜像状态。") +
    `<div class="env-host-strip"><span>当前节点 <code>${escapeHTML(nodeHost)}</code></span>${regHosts ? `<span>登记地址 <code>${escapeHTML(regHosts)}</code></span>` : ""}<small>任务由当前控制台所在节点直接调度启动。</small></div>
    <div class="env-panels">
      <section class="panel" id="env-py-panel"><div class="rowhead"><h2>Python 执行环境</h2></div><div class="tablewrap"><table><thead><tr><th class="col-fit">环境</th><th class="col-fit">Python 版本</th><th>解释器路径</th><th class="col-fit col-actions">本地状态</th></tr></thead><tbody id="env-py-tbody">${pythons}</tbody></table></div>
      <p class="help">路径相对于本机评测依赖目录。竞品默认直接复用「日评环境」，仅在依赖隔离需要时才需单独安装竞品检索环境。</p></section>
      <section class="panel" id="env-backends-panel"><div id="env-backends-slot">${backendsHtml}</div><p class="help">Agent Memory 使用此镜像组合。Resurface 和 mnemotree 使用任务独立的 SQLite。</p></section>
      <section class="panel cache-panel"><div class="rowhead"><h2>缓存管理</h2><button type="button" id="refresh-cache">刷新统计</button></div>
      <div class="tablewrap"><table><thead><tr><th>缓存类型</th><th class="col-fit num">日评共享缓存</th><th class="col-fit num">任务独立缓存</th><th class="col-fit col-actions">新任务默认</th></tr></thead><tbody>
      ${Object.entries(cacheLabels)
        .map(
          ([key, label]) => `<tr><th scope="row">${label}<small>${cacheHelp[key]}</small></th>
      <td class="col-fit num" data-usage="shared-${key}">读取中…</td><td class="col-fit num" data-usage="tasks-${key}">读取中…</td><td class="col-fit col-actions" data-policy="${key}">读取中…</td></tr>`,
        )
        .join("")}
      </tbody></table></div>
      <p class="help">任务独立缓存仅统计显式使用独立缓存库的任务（默认复用日评共享缓存时为 0 B）。默认开关仅对新建任务生效。</p><p class="cache-error" role="status"></p></section>
    </div>`;

  const panel = main.querySelector(".cache-panel");
  const refresh = panel.querySelector("#refresh-cache");
  const status = panel.querySelector(".cache-error");

  function applyCache(policyVal, usageVal, policyErr = false, usageErr = false) {
    const errors = [];
    for (const [key, label] of Object.entries(cacheLabels)) {
      const cell = panel.querySelector(`[data-policy="${key}"]`);
      if (!policyErr && policyVal) cell.innerHTML = cacheSwitch(key, policyVal[key], `新任务默认启用${label}`);
      else cell.textContent = "未读取";
      for (const scope of ["shared", "tasks"]) {
        panel.querySelector(`[data-usage="${scope}-${key}"]`).textContent =
          !usageErr && usageVal ? cacheSize(usageVal[scope][key], scope) : "读取失败";
      }
    }
    if (policyErr) errors.push("默认开关读取失败");
    if (usageErr) errors.push("缓存统计读取失败");
    status.textContent = errors.length ? errors.join("，") + "，请刷新重试。" : "";
  }

  const cachedEnvCache = readViewCache("env-cache")?.value;
  if (cachedEnvCache) applyCache(cachedEnvCache.policy, cachedEnvCache.usage);

  async function loadCache(showBusy = true) {
    if (showBusy) {
      refresh.disabled = true;
      panel.querySelectorAll("input").forEach((input) => { input.disabled = true; });
    }
    const [policy, usage] = await Promise.allSettled([api("/api/cache-defaults"), api("/api/cache-usage")]);
    if (!panel.isConnected || gen !== state.generation) return;
    const pOk = policy.status === "fulfilled";
    const uOk = usage.status === "fulfilled";
    applyCache(pOk ? policy.value : null, uOk ? usage.value : null, !pOk, !uOk);
    if (pOk && uOk) writeViewCache("env-cache", { policy: policy.value, usage: usage.value });
    refresh.disabled = false;
  }

  panel.onchange = async (event) => {
    const input = event.target;
    const key = input.closest("[data-policy]")?.dataset.policy;
    if (!key) return;
    const enabled = input.checked;
    refresh.disabled = true;
    panel.querySelectorAll("input").forEach((c) => { c.disabled = true; });
    try {
      await api("/api/cache-defaults", { [key]: enabled });
      if (panel.isConnected) notify(`新任务默认${enabled ? "启用" : "关闭"}${cacheLabels[key]}`);
    } catch (err) {
      input.checked = !enabled;
      status.textContent = `默认开关保存失败：${err.message}。请刷新确认。`;
    } finally {
      refresh.disabled = false;
      panel.querySelectorAll("input").forEach((c) => { c.disabled = false; });
    }
  };
  refresh.onclick = () => loadCache(true);

  const envGrid = main.querySelector(".env-panels");
  const bgJobs = [
    loadCache(!cachedEnvCache),
    api("/api/defaults")
      .then((fresh) => {
        if (!fresh || gen !== state.generation || !panel.isConnected) return;
        const prevEnvSig = JSON.stringify(state.settings.environments);
        state.settings = fresh;
        if (JSON.stringify(fresh.environments) !== prevEnvSig) {
          const updated = renderEnvTables(fresh.environments);
          const pyBody = document.getElementById("env-py-tbody");
          const bkSlot = document.getElementById("env-backends-slot");
          if (pyBody) pyBody.innerHTML = updated.pythons;
          if (bkSlot) bkSlot.innerHTML = updated.backendsHtml;
        }
      })
      .catch(() => {}),
    mountEnvironmentOpsPanels(envGrid),
  ];
  if (!cachedEnvCache) await Promise.allSettled(bgJobs);
}
