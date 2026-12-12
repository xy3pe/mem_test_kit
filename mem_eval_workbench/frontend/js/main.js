// Web Workbench native ES Module entrypoint: hydrates session defaults, mounts theme toggle, and starts hash router.
import { applyInstanceBadge, getDefaults } from "./core/api.js";
import { hydrateDefaultsFromSession } from "./core/cache.js";
import { initThemeToggle } from "./core/dom.js";
import { createRouter } from "./core/router.js";
import { state } from "./core/state.js";

// Lazy page modules: warm the browser module cache on idle so the first navigation skips the network.
const PREFETCH_MODULES = [
  "./pages/tasks-list.js",
  "./components/profile-editor.js",
  "./pages/tasks-detail.js",
  "./pages/suite-detail.js",
  "./pages/tasks-create.js",
  "./pages/tasks-routine-launch.js",
  "./pages/inspector-page.js",
  "./pages/daily-overview.js",
  "./pages/profiles-workbench.js",
  "./pages/environments-page.js",
];

function preloadModules(modules) {
  for (const rel of modules) {
    const link = document.createElement("link");
    link.rel = "modulepreload";
    link.href = new URL(rel, import.meta.url).href;
    document.head.appendChild(link);
  }
}

async function bootstrap() {
  state.main = document.querySelector("main");
  const hydrated = hydrateDefaultsFromSession();
  if (hydrated) {
    state.settings = hydrated;
    applyInstanceBadge(hydrated);
  }
  initThemeToggle();

  const handlers = {
    tasks: async ({ gen, query, defaultsP, opts }) => {
      // Start both rendering dependencies alongside the entry module on a direct visit.
      if (gen === 1) preloadModules(["./pages/tasks-list-render.js", "./pages/tasks-routines.js"]);
      const { listPage } = await import("./pages/tasks-list.js");
      return listPage(gen, query, defaultsP, opts);
    },
    launch: async ({ gen, query, defaultsP }) => {
      const params = new URLSearchParams(query);
      const plan = params.get("plan");
      if (plan) {
        const { showRoutineLaunch } = await import("./pages/tasks-routine-launch.js");
        return showRoutineLaunch(gen, plan, defaultsP);
      }
      const { launchPage } = await import("./pages/tasks-create.js");
      return launchPage(gen, params, defaultsP);
    },
    suite: async ({ gen, id, defaultsP, opts }) => {
      if (!id) return handlers.tasks({ gen, query: "", defaultsP, opts });
      const { suiteDetailPage } = await import("./pages/suite-detail.js");
      return suiteDetailPage(decodeURIComponent(id), gen, defaultsP, opts);
    },
    task: async ({ gen, id, defaultsP, opts }) => {
      if (!id) return handlers.tasks({ gen, query: "", defaultsP, opts });
      const { taskDetailPage } = await import("./pages/tasks-detail.js");
      return taskDetailPage(id, gen, defaultsP, opts);
    },
    configs: async ({ gen, query, defaultsP, opts }) => {
      const { profilesPage } = await import("./pages/profiles-workbench.js");
      return profilesPage(gen, query, defaultsP, opts);
    },
    profiles: async ({ gen, query, defaultsP, opts }) => {
      const { profilesPage } = await import("./pages/profiles-workbench.js");
      return profilesPage(gen, query, defaultsP, opts);
    },
    "profile-new": async ({ gen, id, query, defaultsP }) => {
      const { profileEditorPage } = await import("./components/profile-editor.js");
      return profileEditorPage(gen, "profile-new", id, new URLSearchParams(query || ""), defaultsP);
    },
    "profile-edit": async ({ gen, id, query, defaultsP }) => {
      const { profileEditorPage } = await import("./components/profile-editor.js");
      return profileEditorPage(gen, "profile-edit", id, new URLSearchParams(query || ""), defaultsP);
    },
    "profile-copy": async ({ gen, id, query, defaultsP }) => {
      const { profileEditorPage } = await import("./components/profile-editor.js");
      return profileEditorPage(gen, "profile-copy", id, new URLSearchParams(query || ""), defaultsP);
    },
    "profile-diff": async ({ gen, query }) => {
      const { profileDiffPage } = await import("./components/profile-editor.js");
      return profileDiffPage(gen, new URLSearchParams(query || ""));
    },
    environments: async ({ gen, defaultsP }) => {
      const { environmentPage } = await import("./pages/environments-page.js");
      return environmentPage(gen, defaultsP);
    },
    storage: async ({ gen, query }) => {
      const { storagePage } = await import("./pages/inspector-page.js");
      return storagePage(gen, query);
    },
    daily: async ({ gen, query, opts }) => {
      const { dailyPage } = await import("./pages/daily-overview.js");
      return dailyPage(gen, query, opts);
    },
  };

  const router = createRouter({ handlers, getDefaults });
  await router.start();
  const onIdle = window.requestIdleCallback || ((cb) => setTimeout(cb, 1500));
  if (!navigator.connection?.saveData) onIdle(() => preloadModules(PREFETCH_MODULES));
}

bootstrap();
