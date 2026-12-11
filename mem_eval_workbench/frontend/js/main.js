// Web Workbench native ES Module entrypoint: hydrates session defaults, mounts theme toggle, and starts hash router.
import { profileDiffPage, profileEditorPage } from "./components/profile-editor.js";
import { applyInstanceBadge, getDefaults } from "./core/api.js";
import { hydrateDefaultsFromSession } from "./core/cache.js";
import { initThemeToggle } from "./core/dom.js";
import { createRouter } from "./core/router.js";
import { state } from "./core/state.js";
import { dailyPage } from "./pages/daily-overview.js";
import { environmentPage } from "./pages/environments-page.js";
import { storagePage } from "./pages/inspector-page.js";
import { profilesPage } from "./pages/profiles-workbench.js";
import { suiteDetailPage } from "./pages/suite-detail.js";
import { launchPage } from "./pages/tasks-create.js";
import { taskDetailPage } from "./pages/tasks-detail.js";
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
    launch: ({ gen, query, defaultsP }) => launchPage(gen, query, defaultsP),
    suite: ({ gen, id, defaultsP, opts }) =>
      id ? suiteDetailPage(decodeURIComponent(id), gen, defaultsP, opts) : listPage(gen, "", defaultsP, opts),
    task: ({ gen, id, defaultsP, opts }) =>
      id ? taskDetailPage(id, gen, defaultsP, opts) : listPage(gen, "", defaultsP, opts),
    configs: ({ gen, query, defaultsP, opts }) => profilesPage(gen, query, defaultsP, opts),
    profiles: ({ gen, query, defaultsP, opts }) => profilesPage(gen, query, defaultsP, opts),
    "profile-new": ({ gen, id, query, defaultsP }) =>
      profileEditorPage(gen, "profile-new", id, new URLSearchParams(query || ""), defaultsP),
    "profile-edit": ({ gen, id, query, defaultsP }) =>
      profileEditorPage(gen, "profile-edit", id, new URLSearchParams(query || ""), defaultsP),
    "profile-copy": ({ gen, id, query, defaultsP }) =>
      profileEditorPage(gen, "profile-copy", id, new URLSearchParams(query || ""), defaultsP),
    "profile-diff": ({ gen, query }) => profileDiffPage(gen, new URLSearchParams(query || "")),
    environments: ({ gen }) => environmentPage(gen),
    storage: ({ gen, query }) => storagePage(gen, query),
    daily: ({ gen, query, opts }) => dailyPage(gen, query, opts),
  };

  const router = createRouter({ handlers, getDefaults });
  router.start();
}

bootstrap();
