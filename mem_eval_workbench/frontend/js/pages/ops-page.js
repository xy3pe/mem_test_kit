// Operations panels (Static SUT Schema, daily_prune cleanup, Regression Gate Webhook) for #/environments.
import { api } from "../core/api.js";
import { readViewCache, writeViewCache } from "../core/cache.js";
import { notify } from "../core/dom.js";
import { escapeHTML } from "../core/format.js";

const DEFAULT_ALERT_POLICY = {
  enabled: false,
  webhook_url: "",
  max_score_drop_pct: 3.0,
  max_retrieval_p95_increase_pct: 25.0,
  notify_on_judge_change: true,
};

export async function mountEnvironmentOpsPanels(envGrid) {
  if (!envGrid) return;
  const host = document.createElement("div");
  host.className = "env-ops-grid";
  envGrid.appendChild(host);

  const fetchOps = async () => {
    const [schemaRes, alertRes] = await Promise.allSettled([
      api("/api/sut-schema"),
      api("/api/alerts/policy"),
    ]);
    return {
      sc: schemaRes.status === "fulfilled" ? schemaRes.value : null,
      ap: alertRes.status === "fulfilled" ? alertRes.value : DEFAULT_ALERT_POLICY,
      ok: schemaRes.status === "fulfilled" && alertRes.status === "fulfilled",
    };
  };

  function renderOps(sc, ap) {
    if (!host.isConnected) return;
    const schemaBadge =
      sc?.source === "sut_file"
        ? '<span class="badge succeeded">SUT 静态 Schema</span>'
        : '<span class="badge">内置 Schema 回退</span>';

    host.innerHTML = `
      <section class="panel ops-span-full">
        <div class="rowhead">
          <h2>SUT 静态配置 Schema 自省（零代码执行）</h2>
          ${schemaBadge}
        </div>
        <p class="help wb-help-flush">
          ${
            sc
              ? `来源：<code>${escapeHTML(sc.schema_file || "bundled")}</code> · 已纳管参数 <strong>${sc.parameter_count}</strong> 项（SUT 扩展新增 ${sc.extra_parameter_count} 项）${sc.fallback_reason ? ` · ${escapeHTML(sc.fallback_reason)}` : ""}`
              : "无法读取 SUT Schema 元信息"
          }
        </p>
      </section>

      <section class="panel">
        <div class="rowhead"><h2>历史产物与存储清理（daily_prune）</h2></div>
        <p class="help wb-help-top">安全回收超期重型中间产物，永久保留全部 daily_eval_report / daily-summary / daily-trend。</p>
        <div class="form-row">
          <label>保留最近天数（keep_days）<input type="number" id="ops-keep-days" value="7" min="1" max="365" /></label>
        </div>
        <label class="switch-inline wb-check-block"><span class="memory-switch"><input type="checkbox" role="switch" id="ops-skip-backend" checked /><span aria-hidden="true"></span></span>仅清理磁盘重型中间产物（跳过在线后端连接）</label>
        <div class="wb-action-bar">
          <button type="button" id="ops-prune-dry">预览可清理空间（Dry-Run）</button>
          <button type="button" class="danger-btn" id="ops-prune-apply">执行清理（Apply）</button>
          <span id="ops-prune-status" class="wb-status-inline" role="status"></span>
        </div>
        <pre id="ops-prune-out" class="wb-pre" hidden></pre>
      </section>

      <section class="panel">
        <div class="rowhead">
          <h2>回归门禁与 Webhook 告警</h2>
          <span class="badge ${ap.enabled ? "succeeded" : ""}" id="ops-alert-badge">${ap.enabled ? "已启用" : "未启用"}</span>
        </div>
        <form id="ops-alert-form">
          <label class="switch-inline wb-check-block"><span class="memory-switch"><input type="checkbox" role="switch" id="ops-alert-enabled" ${ap.enabled ? "checked" : ""} /><span aria-hidden="true"></span></span>启用每日例行回归 Webhook 推送</label>
          <div class="form-row">
            <label>Webhook URL（HTTP/HTTPS）<input type="url" id="ops-alert-url" value="${escapeHTML(ap.webhook_url || "")}" placeholder="https://hooks.example.com/..." /></label>
          </div>
          <div class="form-row">
            <label>均分退化阈值（pp）<input type="number" id="ops-alert-drop" step="0.1" min="0.1" max="50" value="${ap.max_score_drop_pct ?? 3.0}" /></label>
            <label>检索 P95 退化阈值（%）<input type="number" id="ops-alert-p95" step="1" min="5" max="200" value="${ap.max_retrieval_p95_increase_pct ?? 25.0}" /></label>
          </div>
          <label class="switch-inline wb-check-block"><span class="memory-switch"><input type="checkbox" role="switch" id="ops-alert-judge" ${ap.notify_on_judge_change !== false ? "checked" : ""} /><span aria-hidden="true"></span></span>Judge 模型变更时触发提醒</label>
          <div class="wb-action-bar">
            <button type="submit" class="primary">保存告警策略</button>
            <span id="ops-alert-status" class="wb-status-inline" role="status"></span>
          </div>
        </form>
      </section>`;

    const pruneStatus = host.querySelector("#ops-prune-status");
    const pruneOut = host.querySelector("#ops-prune-out");
    const pruneDryBtn = host.querySelector("#ops-prune-dry");
    const pruneApplyBtn = host.querySelector("#ops-prune-apply");

    async function runPrune(applyFlag) {
      if (applyFlag && !window.confirm("确认执行清理？将回收超期重型中间产物（全部正式报告永久保留）。")) return;
      pruneDryBtn.disabled = true;
      pruneApplyBtn.disabled = true;
      pruneStatus.textContent = applyFlag ? "正在执行清理..." : "正在扫描可回收空间...";
      try {
        const res = await api("/api/maintenance/prune", {
          keep_days: parseInt(host.querySelector("#ops-keep-days").value, 10) || 7,
          apply: applyFlag,
          skip_backend: host.querySelector("#ops-skip-backend").checked,
        });
        if (!host.isConnected) return;
        const t = res.totals || {};
        const bytes = t.reclaimed_bytes ?? t.bytes_reclaimable ?? t.bytes_freed ?? 0;
        const mb = (bytes / (1024 * 1024)).toFixed(2);
        pruneStatus.textContent = `${applyFlag ? "清理完成" : "预览完成"}：扫描 ${t.runs_inspected || 0} 个目录，过期 ${(res.expired_dates || []).length} 天，约 ${mb} MiB。`;
        pruneOut.hidden = false;
        pruneOut.textContent = JSON.stringify({ mode: res.mode, cutoff_date: res.cutoff_date, expired_dates: res.expired_dates, totals: t }, null, 2);
      } catch (e) {
        if (host.isConnected) pruneStatus.textContent = `失败：${e.message}`;
      } finally {
        pruneDryBtn.disabled = false;
        pruneApplyBtn.disabled = false;
      }
    }
    pruneDryBtn.onclick = () => runPrune(false);
    pruneApplyBtn.onclick = () => runPrune(true);

    const alertForm = host.querySelector("#ops-alert-form");
    alertForm.onsubmit = async (ev) => {
      ev.preventDefault();
      const st = host.querySelector("#ops-alert-status");
      const subBtn = alertForm.querySelector('button[type="submit"]');
      st.textContent = "";
      subBtn.disabled = true;
      try {
        const saved = await api("/api/alerts/policy", {
          enabled: host.querySelector("#ops-alert-enabled").checked,
          webhook_url: host.querySelector("#ops-alert-url").value.trim(),
          max_score_drop_pct: Number(host.querySelector("#ops-alert-drop").value),
          max_retrieval_p95_increase_pct: Number(host.querySelector("#ops-alert-p95").value),
          notify_on_judge_change: host.querySelector("#ops-alert-judge").checked,
        });
        if (!host.isConnected) return;
        const badge = host.querySelector("#ops-alert-badge");
        badge.textContent = saved.enabled ? "已启用" : "未启用";
        badge.className = `badge ${saved.enabled ? "succeeded" : ""}`;
        st.textContent = "已保存，下次例行评测自动生效。";
        notify("告警策略已保存");
      } catch (e) {
        if (host.isConnected) st.textContent = `保存失败：${e.message}`;
      } finally {
        subBtn.disabled = false;
      }
    };
  }

  const cachedOps = readViewCache("env-ops");
  if (cachedOps) {
    renderOps(cachedOps.value.sc, cachedOps.value.ap);
    fetchOps()
      .then((fresh) => {
        if (!host.isConnected || !fresh.ok) return;
        const nextEntry = writeViewCache("env-ops", { sc: fresh.sc, ap: fresh.ap });
        if (nextEntry.sig === cachedOps.sig) return;
        const focused = document.activeElement;
        if (focused && host.contains(focused) && focused.matches("input, select, textarea")) return;
        renderOps(fresh.sc, fresh.ap);
      })
      .catch(() => {});
    return;
  }

  const fresh = await fetchOps();
  if (!host.isConnected) return;
  if (fresh.ok) writeViewCache("env-ops", { sc: fresh.sc, ap: fresh.ap });
  renderOps(fresh.sc, fresh.ap);
}
