// In-memory + sessionStorage stale-while-revalidate view cache.

export const viewCache = new Map();
export const SESSION_CACHE_PREFIX = "mem_eval.vc.v2:";
export const SESSION_DEFAULTS_KEY = "mem_eval.defaults.v2";
const SESSION_PERSIST_KEYS = new Set(["tasks", "daily-reports", "profiles"]);

function getStorage(storageOverride) {
  if (storageOverride !== undefined) return storageOverride;
  try {
    return globalThis.sessionStorage || null;
  } catch {
    return null;
  }
}

export function shouldPersistCacheKey(key) {
  return (
    SESSION_PERSIST_KEYS.has(key) ||
    key.startsWith("daily-reports:") ||
    key.startsWith("suite:") ||
    key.startsWith("task:")
  );
}

function remember(key, entry) {
  viewCache.delete(key);
  viewCache.set(key, entry);
  if (viewCache.size > 32) viewCache.delete(viewCache.keys().next().value);
  return entry;
}

export function readViewCache(key, storageOverride) {
  if (viewCache.has(key)) return remember(key, viewCache.get(key));
  if (shouldPersistCacheKey(key)) {
    const storage = getStorage(storageOverride);
    try {
      const raw = storage?.getItem(SESSION_CACHE_PREFIX + key);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object" && "value" in parsed && Number.isFinite(parsed.at)) {
          return remember(key, { ...parsed, sig: JSON.stringify(parsed.value) });
        }
      }
    } catch { /* ignore corrupt or unavailable storage */ }
  }
  return null;
}

export function writeViewCache(key, value, storageOverride) {
  const sig = JSON.stringify(value);
  const entry = { value, at: Date.now(), sig };
  remember(key, entry);
  if (shouldPersistCacheKey(key)) {
    const storage = getStorage(storageOverride);
    try {
      storage?.setItem(SESSION_CACHE_PREFIX + key, `{"at":${entry.at},"value":${sig}}`);
    } catch { /* ignore quota exceeded */ }
  }
  return entry;
}

export function invalidateViewCache(prefix = "", storageOverride) {
  const storage = getStorage(storageOverride);
  if (!prefix) {
    viewCache.clear();
    try {
      if (storage) {
        const toRemove = [];
        for (let i = 0; i < storage.length; i += 1) {
          const k = storage.key(i);
          if (k && k.startsWith(SESSION_CACHE_PREFIX)) toRemove.push(k);
        }
        toRemove.forEach((k) => storage.removeItem(k));
      }
    } catch { /* ignore */ }
    return;
  }
  for (const key of [...viewCache.keys()]) {
    if (key.startsWith(prefix)) viewCache.delete(key);
  }
  try {
    if (storage) {
      const fullPrefix = SESSION_CACHE_PREFIX + prefix;
      const toRemove = [];
      for (let i = 0; i < storage.length; i += 1) {
        const k = storage.key(i);
        if (k && k.startsWith(fullPrefix)) toRemove.push(k);
      }
      toRemove.forEach((k) => storage.removeItem(k));
    }
  } catch { /* ignore */ }
}

export function peekTaskCache(id, storageOverride) {
  const direct = readViewCache(`task:${id}`, storageOverride);
  if (direct && direct.value) return { task: direct.value, sig: direct.sig };
  const listEntry = readViewCache("tasks", storageOverride);
  const rows = listEntry?.value?.items || listEntry?.value?.tasks;
  if (Array.isArray(rows)) {
    const found = rows.find((item) => item && item.id === id);
    if (found) return { task: found, sig: "" };
  }
  return null;
}

export function hydrateDefaultsFromSession(storageOverride) {
  const storage = getStorage(storageOverride);
  try {
    const raw = storage?.getItem(SESSION_DEFAULTS_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === "object" && parsed.subjects) return parsed;
  } catch { /* ignore */ }
  return null;
}

export function persistDefaultsToSession(doc, storageOverride) {
  const storage = getStorage(storageOverride);
  try {
    storage?.setItem(SESSION_DEFAULTS_KEY, JSON.stringify(doc));
  } catch { /* ignore */ }
}
