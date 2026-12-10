// YAML diff page and native YAML import/export modal dialog for SystemProfile editor.
import { api } from "../core/api.js";
import { btn, header } from "../core/dom.js";
import { escapeHTML } from "../core/format.js";
import { getMain, state } from "../core/state.js";

export async function profileDiffPage(gen, params) {
  const main = getMain();
  const a = params.get("a");
  const b = params.get("b");
  if (!a || !b || a === b) throw Error("请选择两份不同的记忆方案");
  const diff = await api("/api/system-profiles/diff?" + new URLSearchParams({ a, b }));
  if (gen !== state.generation) return;
  const rows = diff.yaml_rows;
  const changes = rows.filter((r) => r.kind !== "equal");
  document.title = "方案 YAML 对比 · Agent Memory";
  main.innerHTML =
    header(
      "方案 YAML 对比",
      changes.length ? `共 ${changes.length} 行有差异` : "两份方案的 YAML 完全相同",
      btn("#/configs", "配置列表"),
    ) +
    `<section class="panel yaml-comparison">
    <div class="rowhead"><h2>配置文件</h2><label><input type="checkbox" id="changes-only"> 仅看差异</label></div>
    <div class="yaml-scroll" tabindex="0" aria-label="左右 YAML 逐行对比"><table class="yaml-code"><colgroup><col class="num"><col><col class="num"><col></colgroup><thead><tr>
    <th colspan="2">左侧 · ${escapeHTML(diff.base_label)}</th><th colspan="2">右侧 · ${escapeHTML(diff.head_label)}</th>
    </tr></thead><tbody></tbody></table></div></section>`;
  const cell = (line, side, mark) =>
    `<td class="line-number ${side}">${line?.[0] ?? ""}</td><td class="line-text ${side}"><span aria-hidden="true">${line ? mark : ""}</span><code>${escapeHTML(line?.[1] || "")}</code></td>`;
  const render = () => {
    const only = main.querySelector("#changes-only").checked;
    main.querySelector("tbody").innerHTML =
      (only ? changes : rows)
        .map(
          (r) =>
            `<tr class="diff-${r.kind}">${cell(r.left, "left", r.kind === "equal" ? "" : "−")}${cell(r.right, "right", r.kind === "equal" ? "" : "+")}</tr>`,
        )
        .join("") || '<tr><td colspan="4">没有差异行</td></tr>';
  };
  render();
  main.querySelector("#changes-only").onchange = render;
}

export async function openProfileTextDialog({
  dialog,
  content,
  snapshot,
  agent,
  subject,
  plan,
  record,
  currentName,
  draft,
  reload,
  current,
  setPendingText,
}) {
  dialog.querySelector("h2").textContent = snapshot?.partial
    ? "历史报告 · 部分配置 YAML"
    : agent
      ? "Agent Memory 原生 YAML"
      : "原生参数 YAML";
  content.innerHTML = `<label>配置文件<textarea aria-label="原生 YAML" rows="20" spellcheck="false" ${snapshot ? "readonly" : ""}></textarea></label>
    <p data-error role="alert"></p><div class="actions">
    ${snapshot ? "" : '<label>打开文件 <input type="file" accept=".yml,.yaml"></label>'}
    <button data-copy>复制</button><button data-download>下载 .yml</button>
    ${snapshot ? "" : '<button data-import class="primary">载入画布</button>'}</div>
    ${snapshot?.partial ? '<details><summary>查看归档摘要</summary><pre class="archive-summary"></pre></details>' : ""}`;
  const box = content.querySelector("textarea");
  const info = content.querySelector("[data-error]");
  const apply = content.querySelector("[data-import]");
  const file = content.querySelector("input[type=file]");
  dialog.showModal();
  content.querySelector("[data-copy]").onclick = async () => {
    try {
      await navigator.clipboard.writeText(box.value);
      info.textContent = "已复制原生 YAML";
    } catch {
      box.select();
      info.textContent = "请复制选中的 YAML。";
    }
  };
  content.querySelector("[data-download]").onclick = () => {
    const url = URL.createObjectURL(new Blob([box.value], { type: "text/yaml" }));
    const a = document.createElement("a");
    a.href = url;
    a.download = (plan.name || subject) + (snapshot?.partial ? "-partial.yml" : ".yml");
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  if (snapshot) {
    box.value = snapshot.yaml;
    if (snapshot.partial) {
      content.querySelector(".archive-summary").textContent = JSON.stringify(snapshot.summary, null, 2);
    }
    return;
  }
  box.disabled = file.disabled = apply.disabled = true;
  try {
    box.value = (await api("/api/system-profiles/text", { profile: draft() })).yaml;
  } catch (err) {
    info.textContent = err.message;
  }
  box.disabled = file.disabled = apply.disabled = false;
  box.oninput = () => setPendingText(true);
  file.onchange = async () => {
    if (!file.files.length) return;
    if (file.files[0].size > 524288) {
      info.textContent = "YAML 超过 512 KiB";
      return;
    }
    box.value = await file.files[0].text();
    setPendingText(true);
  };
  apply.onclick = async () => {
    apply.disabled = true;
    try {
      const { profile } = await api("/api/system-profiles/text", {
        yaml: box.value,
        subject,
        access_mode: plan.access_mode,
      });
      if (!dialog.open || !current()) return;
      setPendingText(false);
      await reload({
        ...record,
        ...plan,
        ...profile,
        name: currentName(),
        cutoffs: [...new Set([plan.cutoff, ...plan.extraCutoffs])],
        preferred_model_profile_id: plan.model,
      });
    } catch (err) {
      info.textContent = err.message;
    } finally {
      apply.disabled = false;
    }
  };
}
