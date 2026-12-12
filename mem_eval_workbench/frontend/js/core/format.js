// Pure formatting, label tables, and XSS-safe string helpers (DOM-free).

export function escapeHTML(value) {
  return String(value ?? "").replace(
    /[&<>"']/g,
    (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch],
  );
}

export function opt(val, txt, selected) {
  return `<option value="${escapeHTML(val)}"${val === selected ? " selected" : ""}>${escapeHTML(txt)}</option>`;
}

export const statusLabels = {
  draft: "草稿",
  queued: "排队中",
  running: "运行中",
  stopping: "停止中",
  stopped: "已停止",
  succeeded: "已完成",
  completed: "已完成",
  partial: "部分完成",
  time_boxed: "达到时间上限",
  skipped_time_boxed: "超时跳过",
  incomplete: "未完成",
  failed: "失败",
  interrupted: "已中断",
};

export const SUBJECT_LABELS = {
  agent_memory: "Agent Memory",
  resurface: "Resurface",
  mnemotree: "mnemotree",
};

export const ENGINE_LABELS = {
  in_memory: "内存引擎",
  distributed: "分布式引擎",
  es_milvus: "分布式引擎",
};

export const FEATURE_PACK_LABELS = {
  write_infer: "写入推理",
  hybrid_recall: "混合召回",
  query_rewrite: "查询改写",
  schema_temporal: "实体时序",
  entity_recall: "实体关联",
  layered_index: "分层索引",
  api_rerank: "外部精排",
  overlap_rerank: "词重叠精排",
};

export const CLASSIFIER_LABELS = {
  llm: "LLM 分类",
  keyword: "关键词分类",
};

export const cacheScopeLabels = {
  isolated: "任务独立缓存",
  shared_ro: "复用日评共享缓存（只读，推荐）",
  shared: "复用日评共享缓存（读写）",
};

export const backendModeLabels = {
  external: "外部后端（本机端口）",
  "ephemeral-docker": "按任务临时容器（ephemeral-docker）",
};

export const cacheLabels = { llm: "LLM 缓存", embedding: "Embedding 缓存" };

export const cacheHelp = {
  llm: "复用相同模型请求的响应。",
  embedding: "复用已计算的文本向量。",
};

const LEGACY_ROUTINE_SOURCES = {
  daily: ["daily", "schedule"],
  daily_schedule: ["daily", "schedule"],
  daily_scheduled: ["daily", "schedule"],
  weekly_schedule: ["weekly_locomo", "schedule"],
};

// Mirrors mem_eval_workbench/daily/routine_origin.py: new fields first, legacy trigger_source fallback.
export function routineInfo(x) {
  if (x?.routine_plan || x?.trigger) {
    const plan = Object.hasOwn(ROUTINE_PLAN_LABELS, x.routine_plan) ? x.routine_plan : "";
    return { plan, trigger: x.trigger === "schedule" ? "schedule" : "manual" };
  }
  const [plan, trigger] = Object.hasOwn(LEGACY_ROUTINE_SOURCES, x?.trigger_source)
    ? LEGACY_ROUTINE_SOURCES[x.trigger_source] : ["", "manual"];
  return { plan, trigger };
}

export const ROUTINE_PLAN_LABELS = { daily: "每日例行", weekly_locomo: "周例行" };

export const isScheduledTask = (t) => {
  const r = routineInfo(t);
  if (r.plan || t.trigger || t.trigger_source) return Boolean(r.plan) && r.trigger === "schedule";
  return t.created_by === "daily" || t.created_by === "daily-schedule";
};

export function sourceTag(t) {
  const r = routineInfo(t);
  if (r.plan) {
    const manual = r.trigger === "manual" ? "（手动）" : "";
    return `<span class="source-tag scheduled">${ROUTINE_PLAN_LABELS[r.plan]}${manual}</span>`;
  }
  if (isScheduledTask(t)) return '<span class="source-tag scheduled">每日定时</span>';
  if (t.trigger_source === "profile_suite") {
    return t.daily_is_sweep
      ? '<span class="source-tag suite">参数扫描</span>'
      : '<span class="source-tag suite">对比实验</span>';
  }
  if (t.trigger_source === "daily_manual" || t.trigger_source === "manual") return '<span class="source-tag routine">例行</span>';
  return "";
}

export function sourceLabel(t) {
  const r = routineInfo(t);
  if (r.plan === "weekly_locomo") return r.trigger === "schedule" ? "周六 LoCoMo 全量评测" : "控制台按周评计划手动触发";
  if (r.plan === "daily") return r.trigger === "schedule" ? "每日定时自动触发" : "控制台按日评计划手动触发";
  if (isScheduledTask(t)) return "每日定时自动触发";
  if (t.trigger_source === "profile_suite") {
    return t.daily_is_sweep ? "控制台发起参数扫描" : "控制台发起对比实验";
  }
  if (t.trigger_source === "daily_manual" || t.trigger_source === "manual") return "网页手动触发例行";
  return "手动创建任务";
}

export function time(value) {
  return value
    ? new Date(value).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false })
    : "—";
}

export const percent = (n) => (n == null ? "—" : `${Number(n.toFixed(2))}%`);

export const countRate = (t) =>
  t.completed == null || !t.planned ? null : (100 * t.completed) / t.planned;

export function formatElapsedSeconds(secs) {
  const s = Math.max(0, Math.floor(secs));
  if (s < 60) return `${s} 秒`;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  if (h > 0) return `${h} 时 ${String(m).padStart(2, "0")} 分 ${String(rem).padStart(2, "0")} 秒`;
  return `${m} 分 ${String(rem).padStart(2, "0")} 秒`;
}

export function formatClockDuration(secs) {
  if (secs == null || !Number.isFinite(secs)) return "—";
  const s = Math.max(0, Math.floor(secs));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m ${String(rem).padStart(2, "0")}s`;
  if (m > 0) return `${m}m ${String(rem).padStart(2, "0")}s`;
  return `${rem}s`;
}

export function duration(t) {
  if (!t.started) return "—";
  const secs = Math.max(
    0,
    Math.floor(((t.ended ? Date.parse(t.ended) : Date.now()) - Date.parse(t.started)) / 1000),
  );
  return formatElapsedSeconds(secs);
}

export function shortRepoLabel(url) {
  const raw = String(url || "").trim();
  if (!raw) return "";
  return (
    raw
      .replace(/^https?:\/\/[^/]+\//, "")
      .replace(/^git@[^:]+:/, "")
      .replace(/\.git$/, "")
      .replace(/^\/+|\/+$/g, "") || raw
  );
}

export function formatSutSourceSummary(src) {
  if (!src || typeof src !== "object") return "";
  const repo = src.repo_label || shortRepoLabel(src.repo_url || src.repository || "");
  const ref = String(src.ref || "").trim();
  const commit = String(src.short_commit || "").trim();
  if (repo && ref) return `${repo} @ ${ref}`;
  if (ref) return ref;
  if (repo) return commit ? `${repo} · ${commit}` : repo;
  return commit;
}

export const fmtBatchTime = (v) =>
  String(v || "").replace(/^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})$/, "$1 $2:$3:$4");

export function batchPresetLabel(b, detailed = false) {
  if (b.is_smoke || b.sampling_preset === "smoke_8") {
    return detailed ? "8 题快速冒烟" : "8 题冒烟";
  }
  if (b.sampling_preset === "locomo_refined_full") return "LoCoMo Refined 全量（1,382 题）";
  if (b.sampling_preset === "targeted") return "定向复测";
  if (b.sampling_preset === "custom") return "自选样本";
  const count = /^daily_(\d+)$/.exec(b.sampling_preset || "")?.[1];
  const label = detailed && b.is_formal_daily ? "正式日评" : "正式集";
  return count ? `${count} 题${label}` : label;
}

export function fmtShortBatchDate(batchId) {
  const s = String(batchId || "").trim();
  const m = /^\d{4}-(\d{2}-\d{2})(?:_\d{2}-\d{2}-\d{2})?$/.exec(s);
  return m ? m[1] : s;
}

export function batchKindInfo(b) {
  const routine = routineInfo(b);
  const manualSuffix = routine.trigger === "manual" ? "（手动）" : "";
  if (routine.plan === "weekly_locomo") {
    return {
      isProfileSuite: false, isSweep: false, isRoutine: true, tagLabel: `周例行${manualSuffix}`,
      tagClass: "scheduled", title: `${fmtShortBatchDate(b.batch_id)} LoCoMo 周例行`,
      fullTitle: `${fmtBatchTime(b.batch_id)} LoCoMo 周例行`,
      subtitle: "LoCoMo Refined 全量评测",
      triggerText: routine.trigger === "schedule" ? "周六定时自动触发" : "控制台按周评计划手动触发",
    };
  }
  const src = b.sut_source || {};
  const isProfileSuite = b.trigger_source === "profile_suite";
  const isSweep = isProfileSuite && Boolean(b.is_sweep);
  const isRoutine = !isProfileSuite && (b.kind === "daily_routine" || routine.plan === "daily");
  const tagLabel = isRoutine
    ? `每日例行${manualSuffix}`
    : isSweep
      ? "参数扫描"
      : isProfileSuite
        ? "对比实验"
        : "手动例行";
  const tagClass = isRoutine ? "scheduled" : "suite";
  const isDefaultRepo = !src.repo_label || src.repo_label === "openJiuwen/agent-memory";
  const hasCustomRef = Boolean(src.ref && src.ref !== "mem2.0");
  const hasCustomSut = !isDefaultRepo || hasCustomRef;
  const shortDate = fmtShortBatchDate(b.batch_id);
  const fullTime = fmtBatchTime(b.batch_id);
  const title = isRoutine
    ? `${shortDate} 每日例行`
    : isProfileSuite
      ? !isDefaultRepo
        ? `${src.repo_label}${src.ref ? ` @ ${src.ref}` : ""}`
        : hasCustomRef
          ? `${src.ref} · ${tagLabel}`
          : `mem2.0 · ${tagLabel}`
      : !isDefaultRepo
        ? `${src.repo_label}${src.ref ? ` @ ${src.ref}` : ""}`
        : hasCustomRef
          ? `${src.ref} · ${tagLabel}`
          : `${shortDate} ${tagLabel}`;
  const fullTitle = isRoutine
    ? `${fullTime} 每日例行`
    : isProfileSuite
      ? hasCustomSut
        ? `${src.repo_label || "openJiuwen/agent-memory"}${src.ref ? ` @ ${src.ref}` : ""} · ${fullTime}`
        : `${tagLabel} · ${fullTime}`
      : `${src.repo_label || "手动例行"}${src.ref ? ` @ ${src.ref}` : ""} · ${fullTime}`;
  const subtitle = isRoutine
    ? b.is_official_main === false ? "每日例行（自定义代码来源 / 采样）" : "官方 mem2.0 正式每日例行"
    : isSweep
      ? "1D 参数扫描批次"
      : isProfileSuite
        ? "多方案对比实验批次"
        : "手动例行 / 冒烟运行";
  const triggerText =
    routine.plan === "daily"
      ? routine.trigger === "schedule" ? "每日定时自动触发" : "控制台按日评计划手动触发"
      : isSweep
        ? "控制台发起参数扫描"
        : isProfileSuite
          ? "控制台发起对比实验"
          : b.trigger_source === "daily_manual" || b.trigger_source === "manual"
            ? "控制台手动触发"
            : "命令行 / 外部触发";
  return {
    isProfileSuite,
    isSweep,
    isRoutine,
    tagLabel,
    tagClass,
    title,
    fullTitle,
    subtitle,
    triggerText,
  };
}

export const fmtMs = (v) => (v == null ? "—" : `${Number(v).toFixed(1)} ms`);
export const fmtSec = (v) => (v == null ? "—" : `${Number(v).toFixed(2)} s`);
export const fmtNum = (v) => (v == null ? "—" : Number(v).toLocaleString("zh-CN"));
export const shortFp = (fp) => (fp ? String(fp).slice(0, 8) : "—");

export function cacheSize({ bytes, databases }, scope = "shared") {
  if (!databases) return scope === "tasks" ? "0 B · 默认复用共享缓存" : "0 B";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let size = bytes;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit++;
  }
  return `${size.toLocaleString("zh-CN", { maximumFractionDigits: 1 })} ${units[unit]} · ${databases} 个库`;
}

export function summarizeMethod(prof) {
  const m = prof.method || {};
  if (prof.subject_id === "agent_memory") {
    const engineTxt = ENGINE_LABELS[m.engine] || (m.engine ? String(m.engine) : "内存引擎");
    if (m.base_preset || m.feature_packs) {
      const packs = (m.feature_packs || []).map((id) => FEATURE_PACK_LABELS[id] || id);
      const packTxt = packs.length ? packs.join(" · ") : "基础直写";
      const ovCount = Object.keys(m.overrides || {}).length;
      const ovTxt = ovCount ? ` · +${ovCount} 覆写` : "";
      return `${engineTxt} · ${packTxt}${ovTxt} · Top ${prof.cutoff}`;
    }
    if (m.sdk_profile) return `${engineTxt} · SDK 画布 · Top ${prof.cutoff}`;
    const clsTxt = CLASSIFIER_LABELS[m.classifier] || m.classifier || "关键词分类";
    return `${engineTxt} · 写入推理${m.infer ? "开" : "关"} · ${clsTxt} · Top ${prof.cutoff}`;
  }
  const sp = m.system_params || {};
  const parts = Object.entries(sp).slice(0, 4).map(([k, v]) => `${k}=${v}`);
  parts.push(`Top ${prof.cutoff}`);
  return parts.join(" · ");
}
