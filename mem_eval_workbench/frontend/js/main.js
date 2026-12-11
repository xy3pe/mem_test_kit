// Web Workbench native ES Module entrypoint: hydrates session defaults, mounts theme toggle, and starts hash router.
import { applyInstanceBadge, getDefaults } from "./core/api.js";
import { hydrateDefaultsFromSession } from "./core/cache.js";
import { initThemeToggle } from "./core/dom.js";
import { createRouter } from "./core/router.js";
import { state } from "./core/state.js";
import { listPage } from "./pages/tasks-list.js";

function bootstrap() {
  state.main = document.querySelector("main");
  const hydrated = hydrateDefaultsFromSession();
  if (hydrated) {
    state.settings = hydrated;
    applyInstanceBadge(hydrated);
  }
  initThemeToggle();

  const handlers = {
    tasks: ({ gen, query, defaultsP, opts }) => listPage(gen, query, defaultsP, opts),
    launch: async ({ gen, query, defaultsP }) => {
      const { launchPage } = await import("./pages/tasks-create.js");
      return launchPage(gen, query, defaultsP);
    },
    suite: async ({ gen, id, defaultsP, opts }) => {
      if (!id) return listPage(gen, "", defaultsP, opts);
      const { suiteDetailPage } = await import("./pages/suite-detail.js");
      return suiteDetailPage(decodeURIComponent(id), gen, defaultsP, opts);
    },
    task: async ({ gen, id, defaultsP, opts }) => {
      if (!id) return listPage(gen, "", defaultsP, opts);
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
    environments: async ({ gen }) => {
      const { environmentPage } = await import("./pages/environments-page.js");
      return environmentPage(gen);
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
  router.start();
}

bootstrap();
