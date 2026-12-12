// DOM rendering helpers, notifications, diff launcher, and persisted theme toggle.
import { escapeHTML, opt, statusLabels } from "./format.js";

export { escapeHTML, opt };

export function el(tag, text = "", className = "") {
  const n = document.createElement(tag);
  if (text !== "") n.textContent = text;
  if (className) n.className = className;
  return n;
}

export const badge = (t) =>
  `<span class="badge ${escapeHTML(t.status)}">${escapeHTML(statusLabels[t.status] || t.status)}</span>`;

export const metric = (title, val) =>
  `<div class="metric"><span>${title}</span><strong>${escapeHTML(val)}</strong></div>`;

export const btn = (url, txt, primary = false) =>
  `<a class="btn ${primary ? "primary" : ""}" href="${url}">${txt}</a>`;

export const empty = (title, extra = "") =>
  `<div class="empty"><strong>${escapeHTML(title)}</strong>${extra}</div>`;

export function header(title, sub = "", action = "", back = "") {
  const subtitle = sub ? `<small>${escapeHTML(sub)}</small>` : "";
  const actions = action ? `<div class="actions">${action}</div>` : "";
  return (
    (back ? `<div class="crumb"><a href="#/tasks">任务管理</a> / ${escapeHTML(back)}</div>` : "") +
    `<div class="head"><div><h1>${escapeHTML(title)}</h1>${subtitle}</div>${actions}</div>`
  );
}

export function cacheSwitch(key, enabled, label) {
  return `<span class="memory-switch"><input type="checkbox" role="switch" name="cache_${escapeHTML(key)}" aria-label="${escapeHTML(label)}" ${enabled ? "checked" : ""}><span aria-hidden="true"></span></span>`;
}

export const reportUrl = (id) => `/reports/${encodeURIComponent(id)}/daily_eval_report.html`;
export const reportLink = (id) => `<a href="${reportUrl(id)}" target="_blank" rel="noopener">查看报告 ↗</a>`;
export const storageLink = (id) => `<a href="#/storage?task=${encodeURIComponent(id)}">记忆检视</a>`;

export function notify(msg) {
  const n = typeof document !== "undefined" ? document.querySelector("#notice") : null;
  if (!n) return;
  n.textContent = msg;
  setTimeout(() => {
    if (n.textContent === msg) n.textContent = "";
  }, 4500);
}

export function applyProgressWidths(root) {
  const target = root || (typeof document !== "undefined" ? document.querySelector("main") : null);
  if (!target) return;
  for (const node of target.querySelectorAll("[data-progress-pct]")) {
    const pct = Number(node.dataset.progressPct);
    if (Number.isFinite(pct)) {
      node.style.width = `${Math.max(0, Math.min(100, pct)).toFixed(2)}%`;
    }
  }
}

export function buildUnifiedDiffUrl(baseKey, headKey) {
  const parseKey = (k) => {
    if (typeof k !== "string") return null;
    if (k.startsWith("task:")) return { type: "task", id: k.slice(5) };
    if (k.startsWith("daily:")) {
      const rest = k.slice(6);
      const slash = rest.indexOf("/");
      if (slash < 1) return null;
      return { type: "daily", date: rest.slice(0, slash), run: rest.slice(slash + 1) };
    }
    return null;
  };
  const a = parseKey(baseKey);
  const b = parseKey(headKey);
  if (!a || !b) return "";
  if (a.type === "task" && b.type === "task") {
    return `/diffs/${encodeURIComponent(a.id)}/${encodeURIComponent(b.id)}`;
  }
  if (a.type === "daily" && b.type === "daily") {
    return `/daily-diffs/${encodeURIComponent(a.date)}/${encodeURIComponent(a.run)}/${encodeURIComponent(b.date)}/${encodeURIComponent(b.run)}`;
  }
  if (a.type === "daily" && b.type === "task") {
    return `/task-vs-daily-diff/${encodeURIComponent(b.id)}/${encodeURIComponent(a.date)}/${encodeURIComponent(a.run)}`;
  }
  if (a.type === "task" && b.type === "daily") {
    return `/task-vs-daily-diff/${encodeURIComponent(a.id)}/${encodeURIComponent(b.date)}/${encodeURIComponent(b.run)}/task-base`;
  }
  return "";
}

export function openUnifiedDiff(baseKey, headKey) {
  const url = buildUnifiedDiffUrl(baseKey, headKey);
  if (url) window.open(url, "_blank", "noopener,noreferrer");
}

export function confirmModal({
  title = "确认操作",
  message = "",
  note = "",
  confirmText = "确认",
  cancelText = "取消",
  danger = false,
  requireText = "",
  requireLabel = "请输入以下标识以确认操作",
} = {}) {
  if (typeof document === "undefined") return Promise.resolve(false);
  return new Promise((resolve) => {
    const dlg = document.createElement("dialog");
    dlg.className = "confirm-dialog";
    const needInput = Boolean(requireText);
    const bodyHtml = [
      `<div class="confirm-dialog-head"><h3>${escapeHTML(title)}</h3><button type="button" class="confirm-close" data-cancel aria-label="关闭">×</button></div>`,
      message ? `<p class="confirm-dialog-msg">${escapeHTML(message)}</p>` : "",
      note ? `<p class="confirm-dialog-note">${escapeHTML(note)}</p>` : "",
      needInput
        ? `<div class="confirm-require-box">
            <span class="confirm-require-label">${escapeHTML(requireLabel)}</span>
            <div class="confirm-code-row">
              <code>${escapeHTML(requireText)}</code>
              <button type="button" class="btn-sm" data-copy-req>复制</button>
            </div>
            <input type="text" class="confirm-require-input" data-req-input autocomplete="off" spellcheck="false" placeholder="输入 ${escapeHTML(requireText)}" />
          </div>`
        : "",
      `<div class="confirm-dialog-actions">
        <button type="button" data-cancel>${escapeHTML(cancelText)}</button>
        <button type="button" class="${danger ? "danger-btn" : "primary"}" data-confirm ${needInput ? "disabled" : ""}>${escapeHTML(confirmText)}</button>
      </div>`,
    ].join("");
    dlg.innerHTML = `<form method="dialog" class="confirm-dialog-form">${bodyHtml}</form>`;
    document.body.append(dlg);

    const confirmBtn = dlg.querySelector("[data-confirm]");
    const input = dlg.querySelector("[data-req-input]");
    const copyBtn = dlg.querySelector("[data-copy-req]");
    let settled = false;
    const finish = (ok) => {
      if (settled) return;
      settled = true;
      if (dlg.open) dlg.close();
      dlg.remove();
      resolve(ok);
    };

    if (input) {
      input.addEventListener("input", () => {
        confirmBtn.disabled = input.value.trim() !== requireText;
      });
      input.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          if (!confirmBtn.disabled) finish(true);
        }
      });
    }
    if (copyBtn) {
      copyBtn.addEventListener("click", () => {
        copyText(requireText, "批次 ID");
        input?.focus();
      });
    }
    dlg.querySelectorAll("[data-cancel]").forEach((b) => b.addEventListener("click", () => finish(false)));
    confirmBtn.addEventListener("click", () => finish(true));
    dlg.addEventListener("cancel", (ev) => { ev.preventDefault(); finish(false); });
    dlg.addEventListener("click", (ev) => { if (ev.target === dlg) finish(false); });
    dlg.showModal();
    if (input) input.focus();
    else confirmBtn.focus();
  });
}

export async function copyText(text, label) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      notify(`已复制${label}`);
      return;
    }
  } catch { /* fallback below */ }
  const ta = document.createElement("textarea");
  ta.value = text;
  document.body.append(ta);
  ta.select();
  try {
    document.execCommand("copy");
    notify(`已复制${label}`);
  } catch {
    notify(`复制${label}失败`);
  }
  ta.remove();
}

const THEME_STORAGE_KEY = "mem_eval.workbench.theme";

export function applyTheme(theme) {
  const normalized = theme === "dark" ? "dark" : "light";
  if (typeof document !== "undefined") {
    document.documentElement.dataset.theme = normalized;
    const toggle = document.getElementById("theme-toggle");
    if (toggle) {
      toggle.textContent = normalized === "dark" ? "浅色" : "深色";
      toggle.setAttribute("aria-pressed", String(normalized === "dark"));
    }
  }
  return normalized;
}

export function initThemeToggle() {
  if (typeof document === "undefined") return;
  let initial = "light";
  try {
    const saved = globalThis.localStorage?.getItem(THEME_STORAGE_KEY);
    if (saved === "dark" || saved === "light") initial = saved;
  } catch { /* ignore */ }
  let current = applyTheme(initial);
  const toggle = document.getElementById("theme-toggle");
  if (toggle) {
    toggle.addEventListener("click", () => {
      current = applyTheme(current === "dark" ? "light" : "dark");
      try {
        globalThis.localStorage?.setItem(THEME_STORAGE_KEY, current);
      } catch { /* ignore */ }
    });
  }
}
