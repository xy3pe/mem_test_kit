// Constants, shared mutable state, DOM helpers, and /api/explorer/* HTTP client.
export const PAGE_SIZE = 20;
export const SCOPE_FIELDS = ["org", "space", "user", "agent", "session"];

export const BACKEND_NAMES = { redis: "Redis", elasticsearch: "Elasticsearch", milvus: "Milvus" };
export const BACKEND_LABELS = {
  redis: ["Redis 记忆键", "记录 ID 或文本", "搜索 Redis 记录", "查询记录"],
  elasticsearch: ["Elasticsearch 文档", "关键词", "输入要查询的索引文本", "查询文档"],
  milvus: ["Milvus 向量", "逻辑记录 ID", "输入完整 ID", "筛选向量"],
};
export const TIER_LABELS = [
  ["", "全部层级"],
  ["working", "工作记忆"],
  ["core", "核心记忆"],
  ["episodic", "情景记忆"],
  ["semantic", "语义记忆"],
  ["procedural", "程序记忆"],
  ["archival", "归档记忆"],
];
export const TIER_SHORT_MAP = {
  working: "工作", core: "核心", episodic: "情景",
  semantic: "语义", procedural: "程序", archival: "归档",
};
export const LIFECYCLE_SHORT_MAP = {
  active: "活跃", archived: "归档", superseded: "已替代",
  deleted: "已删除", expired: "已过期",
};
export const TIME_LABELS = {
  t_event: "事件时间", t_ingest: "入库时间", t_valid_from: "生效时间",
  t_valid_to: "失效时间", t_created: "创建时间", t_updated: "更新时间",
  event_time: "事件时间", occurred_at: "发生时间", created_at: "写入时间",
  updated_at: "更新时间", valid_from: "生效时间", valid_until: "失效时间",
};

const searchParams = typeof location !== "undefined" ? new URLSearchParams(location.search) : new URLSearchParams();
export const IS_MCP = searchParams.get("task") === "mcp";
export const TASK_ID = searchParams.get("task") || "";
export const STORE_ID = searchParams.get("store") || "";
export const DEEP_QUERY_ID = searchParams.get("query") || "";
export const DEEP_UNIT_ID = searchParams.get("unit") || "";
export const API_BASE =
  "/api/explorer/" +
  (IS_MCP ? "mcp" : encodeURIComponent(TASK_ID) + "/" + encodeURIComponent(STORE_ID)) +
  "/";

export const st = {
  scope: {},
  apiKey: "",
  offset: 0,
  recordQuery: "",
  view: "records",
  resultsRequest: null,
  detailRequest: null,
  logRequest: null,
  logTimer: null,
  logPage: null,
  followLogs: true,
  backendConfig: null,
  backendScope: "",
  backendQuery: "",
  backendPage: 0,
  questionsData: null,
  questionsFilter: "all",
  questionsSearch: "",
  openQuestionId: DEEP_QUERY_ID || "",
  deepHandled: false,
  userSwitchedView: false,
  verifyContext: null,
  autoSelectNextRecord: false,
  activeQuestionContexts: null,
  detailOriginMeta: null,
};

export const byId = (id) => document.getElementById(id);

export function node(tag, text = "", className = "") {
  const element = document.createElement(tag);
  element.textContent = text;
  if (className) element.className = className;
  return element;
}

export function status(message = "", error = false) {
  const target = byId("status");
  if (!target) return;
  target.textContent = message;
  target.classList.toggle("error", error);
}

export function formatShortTime(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  const m = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/.exec(s);
  return m ? m[1] + " " + m[2] : s;
}

export function shortId(id) {
  const s = String(id || "");
  return s.length > 12 ? s.slice(0, 8) + "…" : s;
}

export function tierFullLabel(tier) {
  const found = TIER_LABELS.find(([v]) => v === tier);
  return found ? found[1] : tier || "未分级";
}

export function printable(value) {
  if (value === null || value === undefined || value === "") return "—";
  return typeof value === "object" ? JSON.stringify(value, null, 2) : String(value);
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

export async function parseJsonSafe(response) {
  const raw = await response.text();
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

export async function call(operation, payload, signal) {
  const headers = {
    "Content-Type": "application/json",
    "X-Requested-With": "XMLHttpRequest",
  };
  if (st.apiKey) headers.Authorization = "Bearer " + st.apiKey;
  const body =
    !IS_MCP && ["elasticsearch", "milvus"].includes(operation)
      ? { ...payload, layer: Number(byId("backend-layer").value) }
      : payload;
  const response = await fetch(API_BASE + operation, {
    method: "POST",
    credentials: "same-origin",
    headers,
    signal,
    body: JSON.stringify(body),
  });
  const data = await parseJsonSafe(response);
  if (!response.ok) {
    const hint = response.status === 401 ? " 请在更多范围选项中设置 API Key。" : "";
    throw new Error(extractErrorMessage(data, "请求失败 (" + response.status + ").") + hint);
  }
  if (data === null) throw new Error("服务返回了非 JSON 内容，请稍后刷新重试。");
  return data;
}

export function startResults(message) {
  st.resultsRequest?.abort();
  st.resultsRequest = new AbortController();
  status(message);
  return st.resultsRequest.signal;
}
