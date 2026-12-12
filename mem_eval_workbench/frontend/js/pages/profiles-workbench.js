// Unified Configuration Management page (#/configs & #/profiles): SystemProfile + ModelProfile.
import { api, getDefaults } from "../core/api.js";
import { readViewCache, writeViewCache } from "../core/cache.js";
import { header } from "../core/dom.js";
import { getMain, state } from "../core/state.js";
import { renderModelProfilesTab } from "./profiles-models.js";
import { fetchPlans } from "../components/routine-plans.js";
import { renderSystemProfilesTab } from "./profiles-systems.js";

export async function profilesPage(gen, query, defaultsP, opts = {}) {
  const main = getMain();
  const fetchFresh = async () => {
    const [, spRes, mpRes, plansResp] = await Promise.all([
      defaultsP || getDefaults(),
      api("/api/system-profiles"),
      api("/api/model-profiles"),
      fetchPlans(),
    ]);
    return { spRes, mpRes, plansResp };
  };
  let bundle = opts.prefetched || null;
  let usedCacheSig = null;
  if (!bundle && !opts.fresh && state.settings) {
    const cached = readViewCache("profiles");
    if (cached) {
      bundle = cached.value;
      usedCacheSig = cached.sig;
    }
  }
  if (!bundle) {
    bundle = await fetchFresh();
    if (gen !== state.generation) return;
    writeViewCache("profiles", bundle);
  }
  const { spRes, mpRes } = bundle;
  if (gen !== state.generation) return;

  let plansResp = bundle.plansResp;
  let sysProfiles = spRes.profiles || [];
  let modProfiles = mpRes.profiles || [];
  const params = new URLSearchParams(query || "");
  let activeTab = params.get("tab") === "models" ? "models" : "system";
  let subjFilter = "all";
  const selectedForDiff = new Set();

  main.innerHTML =
    header("配置管理", "统一托管纯方法记忆方案（SystemProfile）与 5 角色模型预设（ModelProfile）；选择两份方案可逐行对比 YAML。") +
    `<div class="subject-tabs" id="cfg-main-tabs" role="tablist" aria-label="配置管理分类">
      <button type="button" role="tab" data-ptab="system" aria-selected="${activeTab === "system"}">记忆方案（${sysProfiles.length}）</button>
      <button type="button" role="tab" data-ptab="models" aria-selected="${activeTab === "models"}">模型预设（${modProfiles.length}）</button>
    </div>
    <div id="profiles-editor-slot"></div>
    <div id="profiles-body"></div>`;

  const bodyEl = document.getElementById("profiles-body");
  const editorSlot = document.getElementById("profiles-editor-slot");

  function refreshTabCounts() {
    const sysBtn = document.querySelector('#cfg-main-tabs button[data-ptab="system"]');
    const modBtn = document.querySelector('#cfg-main-tabs button[data-ptab="models"]');
    if (sysBtn) sysBtn.textContent = `记忆方案（${sysProfiles.length}）`;
    if (modBtn) modBtn.textContent = `模型预设（${modProfiles.length}）`;
  }

  const renderSystem = () =>
    renderSystemProfilesTab({
      bodyEl,
      gen,
      getPlans: () => plansResp,
      setPlans: (next) => { plansResp = next; },
      getSysProfiles: () => sysProfiles,
      setSysProfiles: (next) => { sysProfiles = next; },
      getSubjFilter: () => subjFilter,
      setSubjFilter: (next) => { subjFilter = next; },
      selectedForDiff,
      refreshTabCounts,
      isActiveTab: () => activeTab === "system",
    });

  const renderModels = () =>
    renderModelProfilesTab({
      bodyEl,
      editorSlot,
      gen,
      getModProfiles: () => modProfiles,
      setModProfiles: (next) => { modProfiles = next; },
      refreshTabCounts,
    });

  document.getElementById("cfg-main-tabs").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-ptab]");
    if (!btn) return;
    state.activeFormDirtyCheck = null;
    activeTab = btn.dataset.ptab;
    document.querySelectorAll("#cfg-main-tabs button").forEach((b) => b.setAttribute("aria-selected", String(b === btn)));
    editorSlot.innerHTML = "";
    if (activeTab === "models") renderModels();
    else renderSystem();
  });

  if (activeTab === "models") {
    renderModels();
  } else {
    renderSystem();
    const wantedProfileId = params.get("profile") || "";
    if (wantedProfileId) {
      const targetProf = sysProfiles.find((x) => x.id === wantedProfileId || x.routine_target_id === wantedProfileId);
      if (targetProf) location.replace("#/profile-edit/" + encodeURIComponent(targetProf.id));
    }
  }

  if (usedCacheSig !== null) {
    fetchFresh()
      .then((freshBundle) => {
        if (gen !== state.generation) return;
        const nextEntry = writeViewCache("profiles", freshBundle);
        if (nextEntry.sig === usedCacheSig) return;
        if (editorSlot.children.length > 0) return;
        plansResp = freshBundle.plansResp;
        sysProfiles = freshBundle.spRes.profiles || [];
        modProfiles = freshBundle.mpRes.profiles || [];
        for (const id of selectedForDiff) if (!sysProfiles.some((p) => p.id === id)) selectedForDiff.delete(id);
        refreshTabCounts();
        if (activeTab === "system") renderSystem();
        else if (activeTab === "models") renderModels();
      })
      .catch(() => {});
  }
}
