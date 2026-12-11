// Shared mutable runtime state, polling scheduler, and live clock ticker.
import { formatClockDuration, formatElapsedSeconds } from "./format.js";

export const state = {
  main: null,
  settings: null,
  settingsPromise: null,
  catalogPromise: null,
  defaultsRefreshedThisLoad: false,
  generation: 0,
  routeAbort: null,
  renderedRouteKey: "",
  activeFormDirtyCheck: null,
  dailyResizeListener: null,
  activeInspectorCleanup: null,
  routeFn: null,
  taskFilter: { q: "", s: "", kind: "all", hideFailed: false, page: 1, pageSize: 10 },
  compareMode: false,
  expandedSuites: new Set(),
  expandedArchived: new Set(),
  suiteLogState: new Map(),
  suiteArchivedOpen: new Set(),
  selectedReports: new Set(),
  selectedDailyDiff: new Set(),
};

let pollTimer = null;
let visibilityCleanup = null;
let clockTimer = null;

export const getMain = () => state.main || (typeof document !== "undefined" ? document.querySelector("main") : null);
export const subjectOf = (cfg) => cfg?.subject_id ?? "agent_memory";
export const subjectLabel = (cfg) => state.settings?.subjects?.[subjectOf(cfg)]?.label || subjectOf(cfg);
export const hasStorage = (task) => subjectOf(task.config) === "agent_memory" && task.status !== "draft";

export function clearScheduledPoll() {
  clearTimeout(pollTimer);
  pollTimer = null;
  if (visibilityCleanup) {
    visibilityCleanup();
    visibilityCleanup = null;
  }
}

export function scheduleVisiblePoll(fn, delayMs) {
  clearScheduledPoll();
  const arm = () => {
    if (typeof document !== "undefined" && document.hidden) {
      const onVisible = () => {
        if (!document.hidden) {
          document.removeEventListener("visibilitychange", onVisible);
          visibilityCleanup = null;
          fn();
        }
      };
      document.addEventListener("visibilitychange", onVisible);
      visibilityCleanup = () => document.removeEventListener("visibilitychange", onVisible);
      return;
    }
    pollTimer = setTimeout(() => {
      pollTimer = null;
      if (typeof document !== "undefined" && document.hidden) arm();
      else fn();
    }, delayMs);
  };
  arm();
}

export function stopLiveClockTicker() {
  clearInterval(clockTimer);
  clockTimer = null;
}

export function tickLiveClocks() {
  const main = getMain();
  if (!main) return;
  const now = Date.now();
  for (const el of main.querySelectorAll("[data-live-since]")) {
    const startMs = Number(el.dataset.liveSince);
    if (!Number.isFinite(startMs)) continue;
    const secs = (now - startMs) / 1000;
    el.textContent =
      el.dataset.liveFmt === "clock" ? formatClockDuration(secs) : formatElapsedSeconds(secs);
  }
  for (const el of main.querySelectorAll("[data-live-until]")) {
    const endMs = Number(el.dataset.liveUntil);
    if (!Number.isFinite(endMs)) continue;
    el.textContent = formatClockDuration((endMs - now) / 1000);
  }
}

export function startLiveClockTicker() {
  stopLiveClockTicker();
  const main = getMain();
  if (main?.querySelector("[data-live-since], [data-live-until]")) {
    clockTimer = setInterval(tickLiveClocks, 1000);
  }
}

export function triggerRoute(opts = {}) {
  if (typeof state.routeFn === "function") return state.routeFn(opts);
  return undefined;
}
