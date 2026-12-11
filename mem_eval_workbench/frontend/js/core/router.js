// Hash router, navigation state sync, legacy route redirects, and dirty-form guard.
import { peekTaskCache, readViewCache } from "./cache.js";
import { btn, empty, escapeHTML } from "./dom.js";
import { clearScheduledPoll, getMain, state, stopLiveClockTicker } from "./state.js";

const CONFIG_PAGES = new Set([
  "configs",
  "profiles",
  "profile-edit",
  "profile-new",
  "profile-copy",
  "profile-diff",
]);

const NAV_TITLES = {
  tasks: "任务管理",
  config: "配置管理",
  environments: "环境管理",
  storage: "记忆检视",
  daily: "日评趋势",
};

export function parseHashRoute(rawHash) {
  const cleaned = String(rawHash || "").replace(/^#\/?/, "");
  const qIdx = cleaned.indexOf("?");
  const path = qIdx >= 0 ? cleaned.slice(0, qIdx) : cleaned;
  const rawQuery = qIdx >= 0 ? cleaned.slice(qIdx + 1) : "";
  const query = rawQuery.split("#")[0];
  const segments = path.split("/");
  const page = segments[0] || "tasks";
  const id = segments[1] || "";
  return { page, id, query, routeKey: `${page}/${id}` };
}

export function resolveNavSection(page) {
  if (CONFIG_PAGES.has(page)) return "config";
  if (page === "environments" || page === "storage" || page === "daily") return page;
  return "tasks";
}

export function redirectLegacyRoute(page, id, query) {
  if (page === "reports") return "#/tasks";
  if (page === "config" || page === "copy") {
    const params = new URLSearchParams(query || "");
    if (id) return `#/configs?profile=${encodeURIComponent(id)}`;
    if (params.get("subject")) return `#/profile-new?subject=${encodeURIComponent(params.get("subject"))}`;
    return "#/configs";
  }
  return null;
}

export function createRouter({ handlers, getDefaults }) {
  let lastHash = location.hash;
  let skipGuardOnce = false;

  async function route(opts = {}) {
    const main = getMain();
    clearScheduledPoll();
    stopLiveClockTicker();
    if (state.routeAbort) state.routeAbort.abort();
    state.routeAbort = new AbortController();
    state.activeFormDirtyCheck = null;
    lastHash = location.hash;

    if (state.dailyResizeListener) {
      window.removeEventListener("message", state.dailyResizeListener);
      state.dailyResizeListener = null;
    }
    if (state.activeInspectorCleanup) {
      try { state.activeInspectorCleanup(); } catch { /* ignore */ }
      state.activeInspectorCleanup = null;
    }

    const gen = ++state.generation;
    const { page, id, query, routeKey } = parseHashRoute(location.hash);

    const legacyTarget = redirectLegacyRoute(page, id, query);
    if (legacyTarget) {
      history.replaceState(null, "", legacyTarget);
      return route(opts);
    }

    main.classList.toggle("is-inspector-page", page === "storage");
    document.body.classList.toggle("is-inspector-page", page === "storage");

    const active = resolveNavSection(page);
    document.querySelectorAll("[data-nav]").forEach((a) => {
      if (a.dataset.nav === active) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    });
    document.title = `${page === "launch" ? "发起评测" : NAV_TITLES[active]} · Agent Memory`;

    const hasWarmCache =
      (page === "tasks" && state.settings && readViewCache("tasks")) ||
      ((page === "configs" || page === "profiles") && state.settings && readViewCache("profiles")) ||
      (page === "daily" && readViewCache("daily-reports")) ||
      (page === "suite" && id && state.settings && readViewCache(`suite:${decodeURIComponent(id)}`)) ||
      (page === "task" && id && state.settings && Boolean(peekTaskCache(id)));

    if (!opts.silent) {
      main.setAttribute("aria-busy", "true");
      if (!main.children.length || (routeKey !== state.renderedRouteKey && !hasWarmCache)) {
        main.innerHTML = `<div class="empty"><p class="muted">正在加载${escapeHTML(NAV_TITLES[active] || "页面")}…</p></div>`;
      }
    }
    state.renderedRouteKey = routeKey;

    try {
      const defaultsP = getDefaults();
      const ctx = { gen, page, id, query, defaultsP, opts };
      if (handlers[page]) {
        await handlers[page](ctx);
      } else {
        await handlers.tasks(ctx);
      }
      if (gen === state.generation && opts.preserveScroll != null) {
        window.scrollTo(0, opts.preserveScroll);
      }
    } catch (err) {
      if (err?.name === "AbortError" || gen !== state.generation) return;
      main.innerHTML = empty(err.message, btn("#/tasks", "返回任务列表"));
    } finally {
      if (gen === state.generation) main.setAttribute("aria-busy", "false");
    }
  }

  function start() {
    state.routeFn = route;
    window.addEventListener("storage", (event) => {
      if (event.key === "mem2.profile.saved") document.getElementById("sp-refresh")?.click();
    });
    window.addEventListener("beforeunload", (ev) => {
      if (state.activeFormDirtyCheck?.()) {
        ev.preventDefault();
        ev.returnValue = "";
      }
    });
    window.addEventListener("hashchange", () => {
      if (skipGuardOnce) {
        skipGuardOnce = false;
        return;
      }
      if (state.activeFormDirtyCheck?.() && location.hash !== lastHash) {
        if (!window.confirm("当前配置有未保存的修改，确认离开吗？")) {
          skipGuardOnce = true;
          location.hash = lastHash;
          return;
        }
      }
      lastHash = location.hash;
      window.scrollTo(0, 0);
      route();
    });
    route();
  }

  return { route, start };
}
