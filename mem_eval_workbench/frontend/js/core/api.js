// Fetch API client with same-origin CSRF header, JSON validation, and cache invalidation.
import { invalidateViewCache, persistDefaultsToSession } from "./cache.js";
import { escapeHTML } from "./dom.js";
import { state } from "./state.js";

const READ_ONLY_POST_PREFIXES = [
  "/api/explorer/",
  "/api/canonical-profile/",
  "/api/memory-config/validate",
  "/api/memory-profile/convert",
  "/api/eval-sets/preview",
  "/api/launch/sweep-preview",
  "/api/daily/resolve-ref",
  "/api/system-profiles/text",
];

export function isReadOnlyPost(path) {
  return READ_ONLY_POST_PREFIXES.some((prefix) => path.startsWith(prefix));
}

export function extractErrorMessage(payload, fallback = "") {
  if (typeof payload === "string") {
    const text = payload.trim();
    return text || fallback;
  }
  if (!payload || typeof payload !== "object") return fallback;
  const err = payload.error;
  if (typeof err === "string" && err.trim()) return err.trim();
  if (err && typeof err === "object") {
    if (typeof err.message === "string" && err.message.trim()) return err.message.trim();
    if (typeof err.code === "string" && err.code.trim()) return err.code.trim();
  }
  const detail = payload.detail;
  if (typeof detail === "string" && detail.trim()) return detail.trim();
  if (Array.isArray(detail) && detail.length > 0) {
    const first = detail[0];
    if (typeof first === "string" && first.trim()) return first.trim();
    if (first && typeof first === "object") {
      const msg = typeof first.msg === "string" ? first.msg.trim() : typeof first.message === "string" ? first.message.trim() : "";
      if (msg) {
        const loc = Array.isArray(first.loc) ? first.loc.map(String).join(".") : "";
        return loc ? `${loc}: ${msg}` : msg;
      }
    }
  } else if (detail && typeof detail === "object" && typeof detail.message === "string" && detail.message.trim()) {
    return detail.message.trim();
  }
  if (typeof payload.message === "string" && payload.message.trim()) return payload.message.trim();
  return fallback;
}

export async function api(path, data, opts = {}) {
  const headers = { "X-Requested-With": "XMLHttpRequest" };
  const fetchOpts =
    data === undefined
      ? { credentials: "same-origin", headers }
      : {
          method: "POST",
          credentials: "same-origin",
          headers: { ...headers, "Content-Type": "application/json" },
          body: JSON.stringify(data),
        };
  if (data === undefined && opts.signal !== null) {
    const sig = opts.signal || state.routeAbort?.signal;
    if (sig) fetchOpts.signal = sig;
  }
  const response = await fetch(path, fetchOpts);
  const rawText = await response.text();
  let obj = null;
  if (rawText) {
    try {
      obj = JSON.parse(rawText);
    } catch {
      obj = null;
    }
  }
  if (!response.ok) {
    throw Error(extractErrorMessage(obj, `服务响应异常（HTTP ${response.status}）`));
  }
  if (obj === null) {
    throw Error("服务返回了非 JSON 内容，请稍后刷新重试");
  }
  if (data !== undefined && !isReadOnlyPost(path)) {
    invalidateViewCache();
  }
  return obj;
}

export function applyInstanceBadge(doc) {
  if (typeof document === "undefined" || !doc?.current_user) return;
  const inst = document.querySelector(".instance");
  if (inst) inst.innerHTML = `<i></i> ${escapeHTML(doc.current_user)}`;
}

export function getDefaults(force = false) {
  if (!force && state.settings) {
    if (!state.defaultsRefreshedThisLoad) {
      state.defaultsRefreshedThisLoad = true;
      getDefaults(true).catch(() => {});
    }
    return Promise.resolve(state.settings);
  }
  if (!force && state.settingsPromise) return state.settingsPromise;
  const p = api("/api/defaults", undefined, { signal: null }).then(
    (doc) => {
      state.settings = doc;
      state.defaultsRefreshedThisLoad = true;
      persistDefaultsToSession(doc);
      applyInstanceBadge(doc);
      if (state.settingsPromise === p) state.settingsPromise = null;
      return doc;
    },
    (err) => {
      if (state.settingsPromise === p) state.settingsPromise = null;
      throw err;
    },
  );
  state.settingsPromise = p;
  return p;
}

export function getCanonicalCatalog(force = false) {
  if (!force && state.catalogPromise) return state.catalogPromise;
  const p = api("/api/canonical-profile/catalog", undefined, { signal: null }).catch((err) => {
    if (state.catalogPromise === p) state.catalogPromise = null;
    throw err;
  });
  state.catalogPromise = p;
  return p;
}
