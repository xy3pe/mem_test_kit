"""Sections 4, 5, and 6 HTML builders for single-subject daily reports."""

from __future__ import annotations

from collections.abc import Mapping
from html import escape
from typing import Any

from mem_eval_workbench.reporting.formatters import (
    as_dict,
    fmt_actual_logical,
    fmt_llm_stage,
    fmt_num,
    fmt_pct,
    fmt_ret_cache_label,
    row_ret_ms,
    row_user_e2e_s,
    tok_actual_val,
    tok_logical_val,
    top_token_sort_key,
)
from mem_eval_workbench.reporting.html_sections import html_table
from mem_eval_workbench.reporting.theme import render_stacked_bar_html


def _tok_pair(bucket: Any) -> str:
    return escape(fmt_actual_logical(tok_actual_val(bucket), tok_logical_val(bucket)))


def render_section4_html(
    s4: Mapping[str, Any], primary_cutoff: int, multi_cutoff: bool
) -> tuple[str, str]:
    """Render Section 4 stage token summary and top-10 token hotspot table."""
    tot = s4["totals_by_stage"]
    stage_pairs = (
        ("history_build", "记忆构建"),
        ("retrieval", "记忆检索"),
        ("answer", "答案生成"),
        ("judge", "自动判分"),
    )
    sec4_sum = html_table(
        [
            "阶段",
            "实际调用\n次数",
            "输入 Token",
            "输出 Token",
            "LLM 实际\n消耗 Token",
            "LLM 含缓存\n等效 Token",
            "Embedding\nToken",
        ],
        [
            [
                lbl,
                fmt_num(tot[k]["upstream_requests"]),
                fmt_num(tot[k]["prompt_tokens"]),
                fmt_num(tot[k]["completion_tokens"]),
                fmt_num(tot[k]["total_tokens"]),
                fmt_num(tot[k]["logical_total_tokens"]),
                fmt_num(tot[k]["embedding_tokens"]),
            ]
            for k, lbl in stage_pairs
        ]
        + [
            [
                "合计",
                f"{fmt_num(tot['all_llm']['upstream_requests'])} + "
                f"{fmt_num(tot['all_embedding']['upstream_requests'])}",
                fmt_num(tot["all_llm"]["prompt_tokens"]),
                fmt_num(tot["all_llm"]["completion_tokens"]),
                fmt_num(tot["all_llm"]["total_tokens"]),
                fmt_num(tot["all_llm"]["logical_total_tokens"]),
                fmt_num(tot["all_embedding"]["total_tokens"]),
            ]
        ],
        col_classes=["col-nowrap", "num", "num", "num", "num", "num", "num"],
    )
    pool = (
        [r for r in s4["questions"] if int(r.get("top_k", 0)) == primary_cutoff]
        if multi_cutoff
        else s4["questions"]
    ) or s4["questions"]
    top_rows = sorted(pool, key=top_token_sort_key, reverse=True)[:10]
    if not top_rows:
        return sec4_sum, '<p class="note">暂无逐题 Token 记录。</p>'
    rows_html: list[str] = []
    for r in top_rows:
        st = r["stages"]
        q_tok = escape(
            fmt_actual_logical(
                tok_actual_val(r, "query_llm_total_tokens"),
                tok_logical_val(r, "query_llm_logical_total_tokens", "query_llm_total_tokens"),
            )
        )
        al_tok = escape(
            fmt_actual_logical(
                tok_actual_val(r, "allocated_llm_total_tokens"),
                tok_logical_val(
                    r, "allocated_llm_logical_total_tokens", "allocated_llm_total_tokens"
                ),
            )
        )
        qid = escape(str(r["query_id"]))
        src = escape(str(r["source_id"]))
        tk = escape(str(r["top_k"]))
        rows_html.append(
            f'<tr><td class="col-sticky"><button type="button" class="hotspot-qid" '
            f'data-jump-view="token" data-jump-ds="{src}" data-jump-qid="{qid}" '
            f'data-jump-topk="{tk}" title="跳转到统一明细表「详细 Token」视图查看该题">'
            f"<code>{qid}</code></button></td>"
            f'<td class="col-nowrap">{escape(str(r["dataset_name"]))}</td>'
            f'<td class="num">{tk}</td>'
            f'<td class="num col-nowrap">{_tok_pair(st["history_build_allocated"])}</td>'
            f'<td class="num col-nowrap">{_tok_pair(st["retrieval"])}</td>'
            f'<td class="num col-nowrap">{_tok_pair(st["answer"])}</td>'
            f'<td class="num col-nowrap">{_tok_pair(st["judge"])}</td>'
            f'<td class="num col-nowrap"><strong>{q_tok}</strong></td>'
            f'<td class="num col-nowrap">{al_tok}</td>'
            f'<td class="num">{escape(fmt_num(r["allocated_embedding_tokens"]))}</td></tr>'
        )
    sec4_q = (
        f"<h3>Top {len(top_rows)} 最高 Token 消耗题目（按含缓存等效查询 Token 排序）"
        '<button type="button" class="jump-btn" data-jump-view="token" '
        f'data-jump-sort="tok_logical_desc">在统一明细表「详细 Token」视图查看全部 '
        f"({len(s4['questions'])} 题) →</button></h3>"
        '<div class="scroll"><table class="wide-table"><thead><tr>'
        '<th class="col-sticky">题目 ID（点击定位）</th><th class="col-nowrap">数据集</th>'
        '<th class="num">Top K</th>'
        '<th class="num">记忆构建均摊<br>（实际 / 等效）</th>'
        '<th class="num">记忆检索<br>（实际 / 等效）</th>'
        '<th class="num">答案生成<br>（实际 / 等效）</th>'
        '<th class="num">自动判分<br>（实际 / 等效）</th>'
        '<th class="num">单题查询 Token<br>（实际 / 等效）</th>'
        '<th class="num">单题均摊总 Token<br>（实际 / 等效）</th>'
        f'<th class="num">均摊<br>Embedding</th></tr></thead>'
        f"<tbody>{''.join(rows_html)}</tbody></table></div>"
    )
    return sec4_sum, sec4_q


def _render_latency_profile_html(lp: Mapping[str, Any]) -> str:
    lw, lr = as_dict(lp.get("write")), as_dict(lp.get("retrieval"))
    le, lb = as_dict(lp.get("user_e2e")), as_dict(lp.get("benchmark_wall"))
    rtot = as_dict(lr.get("transport_totals_ms"))
    blocks: list[str] = []
    ret_bar = render_stacked_bar_html(
        [
            {
                "label": "本地引擎（ES/Milvus/排序）",
                "value": rtot.get("local_engine_ms") or 0.0,
                "display": f"{fmt_num((rtot.get('local_engine_ms') or 0.0) / 1000.0, digits=1)}s",
                "color": "#0f766e",
            },
            {
                "label": "上游模型/Embedding",
                "value": rtot.get("upstream_http_ms") or 0.0,
                "display": f"{fmt_num((rtot.get('upstream_http_ms') or 0.0) / 1000.0, digits=1)}s",
                "color": "#f59e0b",
            },
            {
                "label": "限流排队等待",
                "value": rtot.get("admission_wait_ms") or 0.0,
                "display": f"{fmt_num((rtot.get('admission_wait_ms') or 0.0) / 1000.0, digits=1)}s",
                "color": "#ef4444",
            },
        ],
        title="检索阶段耗时构成（本地引擎 vs 上游模型 vs 限流排队）",
        subtitle=(
            f"冷请求 {lr.get('cold_count', 0)} · 暖缓存 {lr.get('warm_count', 0)}"
            f"（冷占比 {fmt_pct(lr.get('cold_ratio_percent'))}）"
        ),
    )
    if ret_bar:
        blocks.append(ret_bar)
    w_mode = lw.get("write_mode", "sync")
    w_mode_lbl = "异步抽取" if w_mode == "async" else "同步写入"
    w_gran_lbl = "按批均摊" if lw.get("write_granularity", "turn") == "batch" else "逐条"
    hist_scale = (
        " / ".join(
            f"{b['label']} P95 {fmt_num(as_dict(b.get('local_engine_ms')).get('p95'), digits=1)}ms"
            for b in (lr.get("by_history_length") or ())
        )
        or "—"
    )
    ack, eff = as_dict(lw.get("add_ack_ms")), as_dict(lw.get("effective_turn_ms"))
    net = as_dict(lr.get("net_ms"))
    loc = as_dict(lr.get("local_engine_ms"))
    e2e = as_dict(le.get("net_seconds"))
    first_p50 = fmt_num(as_dict(lw.get("first_turn_ack_ms")).get("p50"), digits=1)
    steady_p50 = fmt_num(as_dict(lw.get("steady_turn_ack_ms")).get("p50"), digits=1)
    drain_s = fmt_num(as_dict(lw.get("async_drain_ms")).get("total", 0) / 1000.0, digits=1)
    drain_note = f" · 后台排空 {drain_s}s" if w_mode == "async" else ""
    cold_d, warm_d = as_dict(lr.get("cold_ms")), as_dict(lr.get("warm_ms"))
    cold_ans = as_dict(le.get("cold_answer_seconds"))
    blocks.append(
        "<h3>可比性能画像（写入 / 检索 / 用户侧 E2E）</h3>"
        + html_table(
            ["性能维度", "样本数", "均值", "P50", "P95", "P99", "关键拆解"],
            [
                [
                    f"写入接口返回（{w_mode_lbl} · {w_gran_lbl}）",
                    ack.get("count", 0),
                    f"{fmt_num(ack.get('mean'), digits=1)} ms",
                    f"{fmt_num(ack.get('p50'), digits=1)} ms",
                    f"{fmt_num(ack.get('p95'), digits=1)} ms",
                    f"{fmt_num(ack.get('p99'), digits=1)} ms",
                    f"首条 P50 {first_p50} ms · 稳态 P50 {steady_p50} ms",
                ],
                [
                    "写入端到端就绪均摊（含后台排空）",
                    lw.get("turns_count", 0),
                    f"{fmt_num(lw.get('weighted_effective_turn_ms'), digits=1)} ms",
                    f"{fmt_num(eff.get('p50'), digits=1)} ms",
                    f"{fmt_num(eff.get('p95'), digits=1)} ms",
                    f"{fmt_num(eff.get('p99'), digits=1)} ms",
                    f"吞吐 {fmt_num(lw.get('overall_turns_per_second'), digits=2)} "
                    f"turns/s{drain_note}",
                ],
                [
                    "检索耗时（去限流净值）",
                    net.get("count", 0),
                    f"{fmt_num(net.get('mean'), digits=1)} ms",
                    f"{fmt_num(net.get('p50'), digits=1)} ms",
                    f"{fmt_num(net.get('p95'), digits=1)} ms",
                    f"{fmt_num(net.get('p99'), digits=1)} ms",
                    f"冷 P50/P95 {fmt_num(cold_d.get('p50'), digits=1)}/"
                    f"{fmt_num(cold_d.get('p95'), digits=1)} ms · "
                    f"暖 P50/P95 {fmt_num(warm_d.get('p50'), digits=1)}/"
                    f"{fmt_num(warm_d.get('p95'), digits=1)} ms",
                ],
                [
                    "检索本地引擎（ES/Milvus/排序）",
                    loc.get("count", 0),
                    f"{fmt_num(loc.get('mean'), digits=1)} ms",
                    f"{fmt_num(loc.get('p50'), digits=1)} ms",
                    f"{fmt_num(loc.get('p95'), digits=1)} ms",
                    f"{fmt_num(loc.get('p99'), digits=1)} ms",
                    f"历史规模扩展：{hist_scale}",
                ],
                [
                    "用户侧 E2E（检索+作答，不含判分）",
                    e2e.get("count", 0),
                    f"{fmt_num(e2e.get('mean'), digits=2)} s",
                    f"{fmt_num(e2e.get('p50'), digits=2)} s",
                    f"{fmt_num(e2e.get('p95'), digits=2)} s",
                    f"{fmt_num(e2e.get('p99'), digits=2)} s",
                    f"冷作答 P50/P95 {fmt_num(cold_ans.get('p50'), digits=2)}/"
                    f"{fmt_num(cold_ans.get('p95'), digits=2)} s · "
                    f"答案缓存命中 {fmt_pct(le.get('answer_cache_hit_rate_percent'))} · "
                    f"吞吐 {fmt_num(lb.get('effective_qpm'), digits=2)} 题/分",
                ],
            ],
            col_classes=["col-nowrap", "num", "num", "num", "num", "num", ""],
        )
    )
    return "\n".join(blocks)


def render_section5_html(
    s5: Mapping[str, Any], primary_cutoff: int, multi_cutoff: bool
) -> tuple[str, str, str]:
    """Render Section 5 latency profile, stage summary table, and top-10 slowest retrieval table."""
    dur_sum = s5["summary"]["by_stage_seconds"]
    dur_pairs = (
        ("history_build", "记忆构建（按历史）"),
        ("retrieval", "记忆检索"),
        ("answer", "答案生成"),
        ("user_e2e", "用户侧 E2E（不含判分）"),
        ("judge", "自动判分"),
        ("query_total", "单题评测总计"),
    )
    sec5_sum = html_table(
        [
            "阶段",
            "样本数",
            "累计（秒）",
            "均值（秒）",
            "P50（秒）",
            "P90（秒）",
            "P95（秒）",
            "P99（秒）",
            "最大（秒）",
        ],
        [
            [
                lbl,
                dur_sum[k]["count"],
                fmt_num(dur_sum[k]["total"], digits=2),
                fmt_num(dur_sum[k]["mean"], digits=2),
                fmt_num(dur_sum[k]["p50"], digits=2),
                fmt_num(dur_sum[k]["p90"], digits=2),
                fmt_num(dur_sum[k].get("p95"), digits=2),
                fmt_num(dur_sum[k].get("p99"), digits=2),
                fmt_num(dur_sum[k]["max"], digits=2),
            ]
            for k, lbl in dur_pairs
            if k in dur_sum
        ],
        col_classes=["col-nowrap", *("num" for _ in range(8))],
    )
    lp = as_dict(s5.get("latency_profile"))
    profile_html = _render_latency_profile_html(lp) if lp else ""
    pool = (
        [r for r in s5["questions"] if int(r.get("top_k", 0)) == primary_cutoff]
        if multi_cutoff
        else s5["questions"]
    ) or s5["questions"]
    top_slow = sorted(
        pool, key=lambda r: row_ret_ms(r) if row_ret_ms(r) is not None else -1.0, reverse=True
    )[:10]
    if not top_slow:
        return profile_html, sec5_sum, '<p class="note">暂无逐题耗时记录。</p>'
    trs_list: list[str] = []
    for r in top_slow:
        qid = escape(str(r["query_id"]))
        src = escape(str(r["source_id"]))
        tk = escape(str(r["top_k"]))
        st = r["stages_seconds"]
        trs_list.append(
            f'<tr><td class="col-sticky"><button type="button" class="hotspot-qid" '
            f'data-jump-view="latency" data-jump-ds="{src}" data-jump-qid="{qid}" '
            f'data-jump-topk="{tk}" title="跳转到统一明细表「详细耗时」视图查看该题">'
            f"<code>{qid}</code></button></td>"
            f'<td class="col-nowrap">{escape(str(r["dataset_name"]))}</td>'
            f'<td class="num">{tk}</td>'
            f'<td class="num"><strong>{escape(fmt_num(row_ret_ms(r), digits=1))}</strong></td>'
            f'<td class="num">{escape(fmt_num(r.get("retrieval_local_ms"), digits=1))}</td>'
            f'<td class="col-nowrap">'
            f"{escape(fmt_ret_cache_label(r.get('retrieval_cache_state')))}</td>"
            f'<td class="num">{escape(fmt_num(st.get("answer"), digits=2))}</td>'
            f'<td class="num">{escape(fmt_num(row_user_e2e_s(r), digits=2))}</td>'
            f'<td class="num">{escape(fmt_num(st.get("judge"), digits=2))}</td>'
            f'<td class="num">{escape(fmt_num(st.get("history_build_allocated"), digits=2))}'
            "</td></tr>"
        )
    sec5_q = (
        f"<h3>Top {len(top_slow)} 最慢检索题目"
        '<button type="button" class="jump-btn" data-jump-view="latency" '
        f'data-jump-sort="ret_desc">在统一明细表「详细耗时」视图查看全部 '
        f"({len(s5['questions'])} 题) →</button></h3>"
        '<div class="scroll"><table class="wide-table"><thead><tr>'
        '<th class="col-sticky">题目 ID（点击定位）</th><th class="col-nowrap">数据集</th>'
        '<th class="num">Top K</th>'
        '<th class="num">检索耗时<br>（ms）</th><th class="num">本地引擎<br>（ms）</th>'
        '<th class="col-nowrap">检索冷暖</th><th class="num">答案生成<br>（秒）</th>'
        '<th class="num">用户 E2E<br>（秒）</th><th class="num">自动判分<br>（秒）</th>'
        f'<th class="num">记忆构建<br>（均摊，秒）</th></tr></thead>'
        f"<tbody>{''.join(trs_list)}</tbody></table></div>"
    )
    return profile_html, sec5_sum, sec5_q


def render_section6_html(s6: Mapping[str, Any]) -> tuple[str, str, str]:
    """Render Section 6 cache hit rate summary, per-stage, and per-phase tables."""
    lc, ec = s6["llm_cache"], s6["embedding_cache"]
    sec6_sum = html_table(
        [
            "缓存类型",
            "缓存查询数",
            "命中数",
            "未命中数",
            "跳过缓存",
            "命中率",
            "实际调用次数",
            "节省量",
        ],
        [
            [
                "LLM 响应缓存（按请求）",
                fmt_num(lc["lookups"]),
                fmt_num(lc["hits"]),
                fmt_num(lc["misses"]),
                fmt_num(lc["bypass"]),
                fmt_pct(lc["hit_rate_percent"]),
                fmt_num(lc["upstream_requests"]),
                f"节省 {fmt_num(lc['saved_requests'])} 次请求 / "
                f"{fmt_num(lc['saved_tokens'])} Token",
            ],
            [
                "Embedding 向量缓存（按文本条数）",
                fmt_num(ec["item_lookups"]),
                fmt_num(ec["item_hits"]),
                fmt_num(ec["item_misses"]),
                fmt_num(ec["item_bypass"]),
                fmt_pct(ec["item_hit_rate_percent"]),
                f"{fmt_num(ec['upstream_requests'])} 批 / {fmt_num(ec['upstream_items'])} 条",
                f"节省 {fmt_num(ec['saved_items'])} 条文本向量化",
            ],
            [
                "Embedding 向量缓存（按整批命中）",
                fmt_num(ec["batch_lookups"]),
                fmt_num(ec["fully_cached_batches"]),
                fmt_num(ec["batch_lookups"] - ec["fully_cached_batches"]),
                "—",
                fmt_pct(ec["batch_full_hit_rate_percent"]),
                fmt_num(ec["upstream_requests"]),
                f"部分命中 {fmt_num(ec['partially_cached_batches'])} 批",
            ],
        ],
        col_classes=["col-nowrap", "num", "num", "num", "num", "num", "num", "col-nowrap"],
    )
    sec6_stage = html_table(
        [
            "阶段",
            "缓存查询数",
            "命中数",
            "未命中",
            "跳过缓存",
            "命中率",
            "实际调用次数",
            "节省 Token",
        ],
        [
            [
                fmt_llm_stage(st),
                fmt_num(b["lookups"]),
                fmt_num(b["hits"]),
                fmt_num(b["misses"]),
                fmt_num(b["bypass"]),
                fmt_pct(b["hit_rate_percent"]),
                fmt_num(b["upstream_requests"]),
                fmt_num(b["saved_tokens"]),
            ]
            for st, b in sorted(lc["by_stage"].items())
            if b["requests"] > 0
        ]
        or [["—", "0", "0", "0", "0", "—", "0", "0"]],
        col_classes=["col-nowrap", "num", "num", "num", "num", "num", "num", "num"],
    )
    sec6_phase = html_table(
        [
            "执行阶段",
            "LLM 命中 / 查询",
            "LLM 命中率",
            "Embedding 命中 / 查询（条）",
            "Embedding 命中率",
        ],
        [
            [
                plbl,
                f"{fmt_num(lc['by_phase'][ph]['hits'])} / {fmt_num(lc['by_phase'][ph]['lookups'])}",
                fmt_pct(lc["by_phase"][ph]["hit_rate_percent"]),
                f"{fmt_num(ec['by_phase'][ph]['item_hits'])} / "
                f"{fmt_num(ec['by_phase'][ph]['item_lookups'])}",
                fmt_pct(ec["by_phase"][ph]["item_hit_rate_percent"]),
            ]
            for ph, plbl in (("history_build", "记忆构建阶段"), ("query_eval", "题目评测阶段"))
        ],
        col_classes=["col-nowrap", "num", "num", "num", "num"],
    )
    return sec6_sum, sec6_stage, sec6_phase
