// Constants, formatting, keyword extraction, highlight, and task entry builders for Memory Inspector.
import { el } from "../core/dom.js";
import { percent, ROUTINE_PLAN_LABELS, routineInfo, statusLabels } from "../core/format.js";

export const SAMPLE_PAGE_SIZE = 25;
export const QUESTION_PAGE_SIZE = 25;
export const RECORD_PAGE_SIZE = 20;
export const RECALLED_PAGE_SIZE = 10;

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
export const TIER_SHORT = {
  working: "工作", core: "核心", episodic: "情景",
  semantic: "语义", procedural: "程序", archival: "归档",
};
export const LIFECYCLE_SHORT = {
  active: "活跃", archived: "归档", superseded: "已替代",
  deleted: "已删除", expired: "已过期",
};
export const TIME_FIELD_LABELS = {
  t_event: "事件时间", t_ingest: "入库时间", t_valid_from: "生效时间",
  t_valid_to: "失效时间", t_created: "创建时间", t_updated: "更新时间",
  event_time: "事件时间", occurred_at: "发生时间", created_at: "写入时间",
  updated_at: "更新时间", valid_from: "生效时间", valid_until: "失效时间",
};

const STOPWORDS = new Set([
  "the", "and", "for", "with", "that", "this", "these", "those", "from", "into", "about",
  "have", "has", "had", "was", "were", "are", "been", "being", "will", "would", "could",
  "should", "can", "may", "might", "did", "does", "not", "yes", "no", "you", "your", "yours",
  "our", "their", "his", "her", "its", "who", "what", "when", "where", "which", "why", "how",
  "user", "assistant", "based", "conversation", "mentioned", "worked", "using", "used",
  "during", "after", "before", "between", "under", "over", "also", "just", "very", "more",
  "most", "some", "any", "all", "both", "each", "other", "than", "then", "there", "here",
]);

export function shortTime(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  const m = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/.exec(s);
  return m ? `${m[1]} ${m[2]}` : s;
}

export function shortId(id) {
  const s = String(id || "");
  return s.length > 12 ? `${s.slice(0, 8)}…` : s;
}

export function tierFull(tier) {
  const hit = TIER_LABELS.find(([k]) => k === tier);
  return hit ? hit[1] : tier || "未分级";
}

export function diagTone(code, failed) {
  if (!failed || code === "passed") return "pass";
  if (code && (code.includes("write") || code.includes("extract") || code.includes("error") || code.includes("blocked"))) return "fail";
  return "warn";
}

export function extractKeywords(textList) {
  const out = [];
  const seen = new Set();
  const add = (raw) => {
    const clean = String(raw || "").trim();
    if (clean.length < 2) return;
    const key = clean.toLowerCase();
    if (seen.has(key) || STOPWORDS.has(key)) return;
    seen.add(key);
    out.push(clean);
  };
  const scan = (str) => {
    const matches = String(str || "").match(/[\u4e00-\u9fff]{2,8}|[A-Za-z0-9][A-Za-z0-9_.:-]{1,28}/g) || [];
    for (const rawTok of matches) {
      const tok = rawTok.replace(/^[:._-]+|[:._-]+$/g, "");
      if (tok.length < 2) continue;
      const low = tok.toLowerCase();
      if (/^[a-z]+$/.test(low) && (low.length < 3 || STOPWORDS.has(low))) continue;
      add(tok);
      if (out.length >= 6) return;
    }
  };
  for (const item of textList) {
    if (!item) continue;
    const stripped = String(item).replace(/[.,!?;:"'()（）《》【】]/g, " ").replace(/\s+/g, " ").trim();
    if (stripped.length >= 2 && stripped.length <= 22 && stripped.split(" ").length <= 2) add(stripped);
    scan(stripped);
    if (out.length >= 6) break;
  }
  return out.slice(0, 6);
}

export function appendHighlighted(container, text, queryStr) {
  const content = String(text || "");
  const tokens = String(queryStr || "").trim().split(/\s+/).filter((t) => t.length >= 1);
  if (!tokens.length || !content) {
    container.textContent = content || "（空内容）";
    return;
  }
  const re = new RegExp("(" + tokens.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|") + ")", "gi");
  const parts = content.split(re);
  for (let i = 0; i < parts.length; i++) {
    if (!parts[i]) continue;
    if (i % 2 === 1) container.append(el("mark", parts[i], "mi-hit-mark"));
    else container.append(document.createTextNode(parts[i]));
  }
}

export function printable(val) {
  if (val === null || val === undefined || val === "") return "—";
  return typeof val === "object" ? JSON.stringify(val, null, 2) : String(val);
}

export function formatScopePath(sc) {
  if (!sc || typeof sc !== "object") return "—";
  const parts = [sc.org, sc.space, sc.user, sc.agent, sc.session].filter(Boolean);
  return parts.length ? parts.join(" / ") : "—";
}

export function parseReportIndexQuery(raw) {
  const m = /^#?(\d{1,5})$/.exec(String(raw || "").trim());
  return m ? Number(m[1]) : null;
}

export function fmtBatchHeader(bid) {
  return String(bid || "").replace(/^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})$/, "$1 $2:$3:$4");
}

function fmtShortTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d
    .toLocaleString("zh-CN", {
      timeZone: "Asia/Shanghai",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    })
    .replace(/\//g, "-");
}

function taskKindLabel(t) {
  if (t.id === "mcp") return "MCP 实时";
  if (!t.daily_batch_id) return "单任务";
  if (t.trigger_source === "profile_suite") return t.daily_is_sweep ? "参数扫描" : "对比实验";
  const plan = routineInfo(t).plan;
  if (plan) return ROUTINE_PLAN_LABELS[plan];
  return "手动例行";
}

export function buildTaskEntries(catalog) {
  const entries = (catalog.tasks || []).map((t) => {
    const kind = taskKindLabel(t);
    const timeTxt = t.daily_batch_id
      ? fmtBatchHeader(t.daily_batch_id).slice(5, 16)
      : fmtShortTime(t.started || t.created);
    const st = statusLabels[t.status] || t.status || "";
    const metricTxt = t.score != null ? percent(t.score) : t.planned ? `${t.completed ?? 0}/${t.planned} 题` : "";
    const metaParts = [
      timeTxt,
      t.cutoff ? `Top ${t.cutoff}` : "",
      t.sut_ref || "",
      t.commit ? t.commit.slice(0, 8) : "",
      `#${String(t.id || "").slice(0, 8)}`,
    ].filter(Boolean);
    const searchText = [t.name, t.id, t.daily_batch_id, fmtBatchHeader(t.daily_batch_id), kind, st, t.sut_ref, t.commit, timeTxt]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return { ...t, kind, timeTxt, statusLabel: st, metricTxt, metaLine: metaParts.join(" · "), searchText };
  });
  if (catalog.mcp) {
    entries.push({
      id: "mcp",
      name: "本机 MCP 运行时",
      kind: "MCP 实时",
      timeTxt: "实时",
      status: "running",
      statusLabel: "实时",
      metricTxt: "",
      metaLine: "Streamable HTTP · 实时连接",
      daily_batch_id: "",
      has_report: false,
      searchText: "mcp 本机 实时 运行时",
    });
  }
  return entries;
}
