// SystemProfile tab renderer & actions for #/configs.
import { fetchPlans, planBadges } from "../components/routine-plans.js";
import { api } from "../core/api.js";
import { notify } from "../core/dom.js";
import { escapeHTML, shortFp, SUBJECT_LABELS, summarizeMethod } from "../core/format.js";
import { state } from "../core/state.js";

export function renderSystemProfilesTab({
  bodyEl, gen, getPlans, setPlans, getSysProfiles, setSysProfiles, getSubjFilter, setSubjFilter,
  selectedForDiff, refreshTabCounts, isActiveTab,
}) {
  const sysProfiles = getSysProfiles();
  const subjFilter = getSubjFilter();
  const filtered = sysProfiles.filter((p) => subjFilter === "all" || p.subject_id === subjFilter);
  const rows = filtered
    .map((p) => {
      const checked = selectedForDiff.has(p.id) ? "checked" : "";
      return `<tr>
        <td class="col-chk"><label class="compare-choice"><input type="checkbox" class="sp-diff-chk" value="${escapeHTML(p.id)}" aria-label="选择对比 ${escapeHTML(p.name)}" ${checked} /></label></td>
        <td><strong>${escapeHTML(p.name)}</strong>${planBadges(p, getPlans())}${p.description ? `<small>${escapeHTML(p.description)}</small>` : ""}</td>
        <td class="col-fit"><span class="badge">${escapeHTML(SUBJECT_LABELS[p.subject_id] || p.subject_id)}</span></td>
        <td class="cell-wrap">${escapeHTML(summarizeMethod(p))}</td>
        <td class="col-fit"><code>v${p.revision || 1}</code> · <code title="${escapeHTML(p.config_fingerprint)}">${escapeHTML(shortFp(p.config_fingerprint))}</code></td>
        <td class="col-fit col-actions">
          <div class="task-links">
            <a href="#/launch?profiles=${encodeURIComponent(p.id)}">发起</a>
            <a target="_blank" rel="noopener" href="#/profile-edit/${encodeURIComponent(p.id)}">编辑 ↗</a>
            <a target="_blank" rel="noopener" href="#/profile-copy/${encodeURIComponent(p.id)}">复制 ↗</a>
            <button type="button" class="link-btn danger-link sp-del" data-id="${escapeHTML(p.id)}">删除</button>
          </div>
        </td>
      </tr>`;
    })
    .join("");

  bodyEl.innerHTML = `<section class="panel">
    <div class="tasks-panel-head">
      <div class="kind-pills" id="cfg-subj-pills" role="group" aria-label="按对象筛选">
        <button type="button" data-sf="all" aria-pressed="${subjFilter === "all"}">全部对象</button>
        <button type="button" data-sf="agent_memory" aria-pressed="${subjFilter === "agent_memory"}">Agent Memory</button>
        <button type="button" data-sf="resurface" aria-pressed="${subjFilter === "resurface"}">Resurface</button>
        <button type="button" data-sf="mnemotree" aria-pressed="${subjFilter === "mnemotree"}">mnemotree</button>
      </div>
      <div class="actions">
        <button type="button" id="sp-refresh">刷新列表</button>
        <button type="button" id="sp-diff-btn" ${selectedForDiff.size === 2 ? "" : "disabled"}>对比方案 ↗</button>
        <select id="sp-new-subj" aria-label="新建方案对象">
          <option value="agent_memory">Agent Memory</option>
          <option value="resurface">Resurface</option>
          <option value="mnemotree">mnemotree</option>
        </select>
        <a class="btn primary" id="sp-new-btn" target="_blank" rel="noopener" href="#/profile-new?subject=agent_memory">新建记忆方案 ↗</a>
      </div>
    </div>
    <div class="tablewrap"><table class="profile-cards">
      <thead><tr><th class="col-chk">对比</th><th>方案名称</th><th class="col-fit">对象</th><th>核心方法摘要</th><th class="col-fit">版本 / 指纹</th><th class="col-fit col-actions">操作</th></tr></thead>
      <tbody>${rows || '<tr><td colspan="6" class="wb-empty-cell">当前筛选下暂无记忆方案</td></tr>'}</tbody>
    </table></div>
  </section>`;

  const rerender = () =>
    renderSystemProfilesTab({
      bodyEl, gen, getPlans, setPlans, getSysProfiles, setSysProfiles, getSubjFilter, setSubjFilter,
      selectedForDiff, refreshTabCounts, isActiveTab,
    });

  bodyEl.querySelector("#cfg-subj-pills")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-sf]");
    if (!btn) return;
    setSubjFilter(btn.dataset.sf);
    rerender();
  });

  bodyEl.querySelectorAll(".sp-diff-chk").forEach((chk) => {
    chk.onchange = () => {
      if (chk.checked) {
        if (selectedForDiff.size >= 2) {
          chk.checked = false;
          notify("最多同时勾选 2 份方案进行对比");
          return;
        }
        selectedForDiff.add(chk.value);
      } else {
        selectedForDiff.delete(chk.value);
      }
      const btn = document.getElementById("sp-diff-btn");
      if (btn) btn.disabled = selectedForDiff.size !== 2;
    };
  });

  document.getElementById("sp-refresh").onclick = async () => {
    try {
      const [profiles, plans] = await Promise.all([api("/api/system-profiles"), fetchPlans()]);
      if (gen !== state.generation || !isActiveTab()) return;
      const fresh = profiles.profiles || [];
      setPlans(plans);
      setSysProfiles(fresh);
      for (const id of selectedForDiff) if (!fresh.some((p) => p.id === id)) selectedForDiff.delete(id);
      refreshTabCounts();
      rerender();
    } catch (error) {
      notify(error.message);
    }
  };

  document.getElementById("sp-diff-btn").onclick = () => {
    if (selectedForDiff.size !== 2) return;
    const [a, b] = selectedForDiff;
    window.open("#/profile-diff?" + new URLSearchParams({ a, b }), "_blank", "noopener");
  };

  document.getElementById("sp-new-subj").onchange = (event) => {
    document.getElementById("sp-new-btn").href = "#/profile-new?subject=" + encodeURIComponent(event.target.value);
  };

  bodyEl.querySelectorAll(".sp-del").forEach((b) => {
    b.onclick = async () => {
      const found = getSysProfiles().find((x) => x.id === b.dataset.id);
      const label = found?.name || b.dataset.id;
      if (!window.confirm(`确认删除记忆方案「${label}」？`)) return;
      b.disabled = true;
      try {
        await api(`/api/system-profiles/${encodeURIComponent(b.dataset.id)}/delete`, {});
        if (gen !== state.generation) return;
        selectedForDiff.delete(b.dataset.id);
        notify("已删除记忆方案");
        const [profiles, plans] = await Promise.all([api("/api/system-profiles"), fetchPlans()]);
        if (gen !== state.generation) return;
        setPlans(plans);
        setSysProfiles(profiles.profiles || []);
        refreshTabCounts();
        rerender();
      } catch (e) {
        b.disabled = false;
        notify(e.message);
      }
    };
  });
}
