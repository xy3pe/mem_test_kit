// 1D Safe Variant Sweep Controls for #/launch.
import { api } from "../core/api.js";
import { escapeHTML, shortFp, SUBJECT_LABELS } from "../core/format.js";

let activeSweepState = null;

export const AGENT_MEMORY_SWEEP_OPTIONS = [
  ["cutoff", "cutoff（检索深度 Top K）"],
  ["fuser.default.target", "fuser.default.target（融合算法）"],
  ["fuser.default.params.fusion_rrf_k", "fuser.default.params.fusion_rrf_k（RRF k）"],
  ["evolver.default.params.dedup_medium_similarity", "evolver.default.params.dedup_medium_similarity（去重相似度）"],
];

export function parseSweepValues(raw, key) {
  return String(raw || "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean)
    .map((tok) => {
      if (tok === "true") return true;
      if (tok === "false") return false;
      if (key === "cutoff" || key.endsWith("_k")) {
        const n = Number(tok);
        if (Number.isInteger(n)) return n;
      }
      if (/^-?\d+(\.\d+)?$/.test(tok)) return Number(tok);
      return tok;
    });
}

export function collectSweepPayload() {
  return activeSweepState;
}

export function mountSweepControls(slot, { selectedProfileIds, onChange }) {
  if (!slot) return null;
  activeSweepState = null;
  slot.innerHTML = `<details class="runtime-fold" id="launch-sweep-fold">
    <summary>1D 参数扫描（可选 · 基于单个方案自动展开多变体对比）</summary>
    <p id="sw-mode-note" class="wb-muted-xs" hidden></p>
    <div class="form-row">
      <label class="switch-inline wb-check-slot"><span class="memory-switch"><input type="checkbox" role="switch" id="sw-enable" /><span aria-hidden="true"></span></span>启用 1D 参数扫描</label>
      <label>参数键名
        <select id="sw-key"></select>
      </label>
      <label>候选值（逗号分隔，2–8 个）
        <input type="text" id="sw-values" placeholder="如 10, 20, 50" />
      </label>
    </div>
    <div class="wb-action-bar">
      <button type="button" id="sw-preview-btn">校验并预览变体</button>
      <span id="sw-status" class="wb-status-inline" role="status"></span>
    </div>
    <div id="sw-preview-list"></div>
  </details>`;

  const enChk = slot.querySelector("#sw-enable");
  const keySel = slot.querySelector("#sw-key");
  const valsInp = slot.querySelector("#sw-values");
  const prevBtn = slot.querySelector("#sw-preview-btn");
  const modeNote = slot.querySelector("#sw-mode-note");
  const stEl = slot.querySelector("#sw-status");
  const listEl = slot.querySelector("#sw-preview-list");
  let lastOptionsSig = "";

  function optionsForProfile(prof) {
    if (!prof || prof.subject_id === "agent_memory") return AGENT_MEMORY_SWEEP_OPTIONS;
    const sp = prof.method?.system_params || {};
    return [
      ["cutoff", "cutoff（检索深度 Top K）"],
      ...Object.keys(sp).map((k) => [k, `${k}（${SUBJECT_LABELS[prof.subject_id] || prof.subject_id} 参数）`]),
    ];
  }

  function syncSelection(pickedProfiles) {
    const picked = Array.isArray(pickedProfiles) ? pickedProfiles : [];
    const disabled = picked.length !== 1;
    const single = picked.length === 1 ? picked[0] : null;
    const opts = optionsForProfile(single);
    const sig = opts.map(([k]) => k).join("|");
    if (sig !== lastOptionsSig) {
      const prevVal = keySel.value;
      const hadPrev = Boolean(lastOptionsSig);
      keySel.innerHTML = opts
        .map(([val, label]) => `<option value="${escapeHTML(val)}">${escapeHTML(label)}</option>`)
        .join("");
      const nextVal = opts.some(([v]) => v === prevVal) ? prevVal : opts[0][0];
      keySel.value = nextVal;
      lastOptionsSig = sig;
      if (hadPrev && nextVal !== prevVal) {
        valsInp.value = "";
        activeSweepState = null;
      }
      stEl.textContent = "";
      listEl.innerHTML = "";
    }
    enChk.disabled = disabled;
    keySel.disabled = disabled;
    valsInp.disabled = disabled;
    prevBtn.disabled = disabled;
    if (disabled) {
      enChk.checked = false;
      activeSweepState = null;
      modeNote.hidden = false;
      modeNote.textContent =
        picked.length === 0
          ? "请先在左侧选择 1 个记忆方案后再配置 1D 参数扫描。"
          : `已勾选 ${picked.length} 个方案，将以多方案对比实验运行；如需 1D 参数扫描请仅保留 1 个基准方案。`;
    } else {
      modeNote.hidden = true;
      modeNote.textContent = "";
      if (enChk.checked) {
        const key = keySel.value;
        const vals = parseSweepValues(valsInp.value, key);
        activeSweepState = vals.length >= 2 ? { param_key: key, values: vals } : null;
      } else {
        activeSweepState = null;
      }
    }
  }

  function syncState() {
    if (!enChk.checked || enChk.disabled) {
      activeSweepState = null;
      onChange?.();
      return;
    }
    const key = keySel.value;
    const vals = parseSweepValues(valsInp.value, key);
    activeSweepState = vals.length >= 2 ? { param_key: key, values: vals } : null;
    onChange?.();
  }

  enChk.onchange = syncState;
  keySel.onchange = syncState;
  valsInp.oninput = syncState;

  prevBtn.onclick = async () => {
    stEl.textContent = "";
    listEl.innerHTML = "";
    const pids = selectedProfileIds();
    if (pids.length !== 1) {
      stEl.textContent = "请先在左侧恰好勾选 1 个基准记忆方案。";
      return;
    }
    const key = keySel.value;
    const vals = parseSweepValues(valsInp.value, key);
    try {
      const res = await api("/api/launch/sweep-preview", {
        profile_id: pids[0],
        param_key: key,
        values: vals,
      });
      enChk.checked = true;
      activeSweepState = { param_key: key, values: vals };
      onChange?.();
      stEl.textContent = `校验通过：将展开为 ${res.variants.length} 个变体方案。`;
      listEl.innerHTML = `<div class="tablewrap wb-mt-12"><table>
        <thead><tr><th class="col-fit">#</th><th>变体名称</th><th class="col-fit">参数值</th><th class="col-fit">指纹</th></tr></thead>
        <tbody>${res.variants
          .map(
            (v) =>
              `<tr><td class="col-fit">${v.index + 1}</td><td class="cell-wrap">${escapeHTML(v.label)}</td><td class="col-fit"><code>${escapeHTML(JSON.stringify(v.value))}</code></td><td class="col-fit"><code>${escapeHTML(shortFp(v.config_fingerprint))}</code>${v.duplicate ? ' <span class="badge">等效</span>' : ""}</td></tr>`,
          )
          .join("")}</tbody>
      </table></div>`;
    } catch (e) {
      stEl.textContent = `校验失败：${e.message}`;
    }
  };
  return { syncSelection };
}
