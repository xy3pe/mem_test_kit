"""Sections 4, 5, and 6 Markdown builders for single-subject daily reports."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from mem_eval_workbench.reporting.formatters import (
    as_dict,
    fmt_actual_logical,
    fmt_llm_stage,
    fmt_num,
    fmt_pct,
    fmt_ret_cache_label,
    md_table,
    row_ret_ms,
    row_user_e2e_s,
    tok_actual_val,
    tok_logical_val,
    top_token_sort_key,
)


def _render_latency_profile_md(lp: Mapping[str, Any]) -> list[str]:
    lw, lr = as_dict(lp.get("write")), as_dict(lp.get("retrieval"))
    le, lb = as_dict(lp.get("user_e2e")), as_dict(lp.get("benchmark_wall"))
    w_mode = lw.get("write_mode", "sync")
    w_mode_txt = "异步抽取" if w_mode == "async" else "同步写入"
    w_gran_txt = "按批均摊" if lw.get("write_granularity", "turn") == "batch" else "逐条"
    ack = as_dict(lw.get("add_ack_ms"))
    eff = as_dict(lw.get("effective_turn_ms"))
    net = as_dict(lr.get("net_ms"))
    loc = as_dict(lr.get("local_engine_ms"))
    e2e = as_dict(le.get("net_seconds"))
    first_p50 = fmt_num(as_dict(lw.get("first_turn_ack_ms")).get("p50"), digits=1)
    steady_p50 = fmt_num(as_dict(lw.get("steady_turn_ack_ms")).get("p50"), digits=1)
    drain_s = fmt_num(as_dict(lw.get("async_drain_ms")).get("total", 0) / 1000.0, digits=1)
    drain_note = f" · 后台排空累计 {drain_s}s" if w_mode == "async" else ""
    cold_p95 = fmt_num(as_dict(lr.get("cold_ms")).get("p95"), digits=1)
    warm_p95 = fmt_num(as_dict(lr.get("warm_ms")).get("p95"), digits=1)
    cold_ans = as_dict(le.get("cold_answer_seconds"))
    rows = [
        [
            f"写入接口返回 ({w_mode_txt}/{w_gran_txt})",
            ack.get("count", 0),
            fmt_num(ack.get("mean"), digits=1) + " ms",
            fmt_num(ack.get("p50"), digits=1) + " ms",
            fmt_num(ack.get("p95"), digits=1) + " ms",
            fmt_num(ack.get("p99"), digits=1) + " ms",
            f"首条 P50 {first_p50} ms · 稳态 P50 {steady_p50} ms",
        ],
        [
            "写入端到端就绪均摊（含后台排空）",
            lw.get("turns_count", 0),
            fmt_num(lw.get("weighted_effective_turn_ms"), digits=1) + " ms",
            fmt_num(eff.get("p50"), digits=1) + " ms",
            fmt_num(eff.get("p95"), digits=1) + " ms",
            fmt_num(eff.get("p99"), digits=1) + " ms",
            f"吞吐 {fmt_num(lw.get('overall_turns_per_second'), digits=2)} turns/s{drain_note}",
        ],
        [
            "检索总耗时（去限流净值）",
            net.get("count", 0),
            fmt_num(net.get("mean"), digits=1) + " ms",
            fmt_num(net.get("p50"), digits=1) + " ms",
            fmt_num(net.get("p95"), digits=1) + " ms",
            fmt_num(net.get("p99"), digits=1) + " ms",
            f"冷请求 {lr.get('cold_count', 0)} · 暖缓存 {lr.get('warm_count', 0)}"
            f"（冷占比 {fmt_pct(lr.get('cold_ratio_percent'))}）",
        ],
        [
            "检索本地引擎耗时（ES/Milvus/排序）",
            loc.get("count", 0),
            fmt_num(loc.get("mean"), digits=1) + " ms",
            fmt_num(loc.get("p50"), digits=1) + " ms",
            fmt_num(loc.get("p95"), digits=1) + " ms",
            fmt_num(loc.get("p99"), digits=1) + " ms",
            f"冷 P95 {cold_p95} ms · 暖 P95 {warm_p95} ms",
        ],
        [
            "用户侧 E2E（检索+作答，不含判分）",
            e2e.get("count", 0),
            fmt_num(e2e.get("mean"), digits=2) + " s",
            fmt_num(e2e.get("p50"), digits=2) + " s",
            fmt_num(e2e.get("p95"), digits=2) + " s",
            fmt_num(e2e.get("p99"), digits=2) + " s",
            f"冷作答 E2E P50/P95 {fmt_num(cold_ans.get('p50'), digits=2)}/"
            f"{fmt_num(cold_ans.get('p95'), digits=2)} s · "
            f"吞吐 {fmt_num(lb.get('effective_qpm'), digits=2)} 题/分",
        ],
    ]
    return [
        "",
        "### 性能画像：写入 / 检索 / 用户侧 E2E（冷暖与同步/异步拆解）",
        "",
        *md_table(["性能维度", "样本数", "均值", "P50", "P95", "P99", "关键拆解"], rows),
    ]


def render_s4_s5_s6_md(
    s4: Mapping[str, Any], s5: Mapping[str, Any], s6: Mapping[str, Any]
) -> list[str]:
    """Render Markdown lines for Sections 4 (tokens), 5 (duration), and 6 (cache)."""
    tot = s4["totals_by_stage"]
    top_tok = sorted(s4.get("questions") or (), key=top_token_sort_key, reverse=True)[:10]
    dur_sum = s5["summary"]["by_stage_seconds"]
    top_slow = sorted(
        s5.get("questions") or (),
        key=lambda r: row_ret_ms(r) if row_ret_ms(r) is not None else -1.0,
        reverse=True,
    )[:10]
    lc, ec = s6["llm_cache"], s6["embedding_cache"]
    stage_pairs = (
        ("history_build", "记忆构建"),
        ("retrieval", "记忆检索"),
        ("answer", "答案生成"),
        ("judge", "自动判分"),
    )
    dur_pairs = (
        ("history_build", "记忆构建（按历史）"),
        ("retrieval", "记忆检索"),
        ("answer", "答案生成"),
        ("user_e2e", "用户侧 E2E（检索+作答，不含判分）"),
        ("judge", "自动判分"),
        ("query_total", "单题评测总计"),
    )
    lines = [
        "",
        "## 4. 每道题的 Token 消耗（分阶段）",
        "",
        f"> {s4['accounting_note']}",
        "",
        "### 分阶段 Token 汇总",
        "",
        *md_table(
            [
                "阶段",
                "实际调用次数",
                "输入 Token",
                "输出 Token",
                "LLM 实际消耗 Token",
                "LLM 含缓存等效 Token",
                "Embedding Token",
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
                    "合计（LLM + Embedding）",
                    f"{fmt_num(tot['all_llm']['upstream_requests'])} + "
                    f"{fmt_num(tot['all_embedding']['upstream_requests'])}",
                    fmt_num(tot["all_llm"]["prompt_tokens"]),
                    fmt_num(tot["all_llm"]["completion_tokens"]),
                    fmt_num(tot["all_llm"]["total_tokens"]),
                    fmt_num(tot["all_llm"]["logical_total_tokens"]),
                    fmt_num(tot["all_embedding"]["total_tokens"]),
                ]
            ],
        ),
        "",
        f"### Top {len(top_tok)} 最高 Token 消耗题目（按单题查询含缓存等效 Token 排序；"
        "完整逐题见第 3 节统一明细表及 `daily_eval_report.json`）",
        "",
        *md_table(
            [
                "数据集",
                "题目 ID",
                "Top K",
                "同历史题数",
                "记忆构建均摊（实际 / 等效）",
                "记忆检索（实际 / 等效）",
                "答案生成（实际 / 等效）",
                "自动判分（实际 / 等效）",
                "单题查询 Token（实际 / 等效）",
                "单题均摊总 Token（实际 / 等效）",
                "均摊 Embedding",
            ],
            [
                [
                    r["dataset_name"],
                    f"`{r['query_id']}`",
                    r["top_k"],
                    r["history_shared_by"],
                    fmt_actual_logical(
                        tok_actual_val(r["stages"]["history_build_allocated"]),
                        tok_logical_val(r["stages"]["history_build_allocated"]),
                    ),
                    fmt_actual_logical(
                        tok_actual_val(r["stages"]["retrieval"]),
                        tok_logical_val(r["stages"]["retrieval"]),
                    ),
                    fmt_actual_logical(
                        tok_actual_val(r["stages"]["answer"]),
                        tok_logical_val(r["stages"]["answer"]),
                    ),
                    fmt_actual_logical(
                        tok_actual_val(r["stages"]["judge"]),
                        tok_logical_val(r["stages"]["judge"]),
                    ),
                    fmt_actual_logical(
                        tok_actual_val(r, "query_llm_total_tokens"),
                        tok_logical_val(
                            r, "query_llm_logical_total_tokens", "query_llm_total_tokens"
                        ),
                    ),
                    fmt_actual_logical(
                        tok_actual_val(r, "allocated_llm_total_tokens"),
                        tok_logical_val(
                            r, "allocated_llm_logical_total_tokens", "allocated_llm_total_tokens"
                        ),
                    ),
                    fmt_num(r["allocated_embedding_tokens"]),
                ]
                for r in top_tok
            ],
        ),
        "",
        "## 5. 每道题的执行时间（分阶段）",
        "",
        f"> {s5['accounting_note']}",
        "",
        "### 分阶段耗时统计（秒）",
        "",
        *md_table(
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
        ),
    ]
    lp = as_dict(s5.get("latency_profile"))
    if lp:
        lines.extend(_render_latency_profile_md(lp))
    lines.extend(
        [
            "",
            f"### Top {len(top_slow)} 最慢检索题目（完整逐题耗时见第 3 节统一明细表及 "
            "`daily_eval_report.json`）",
            "",
            *md_table(
                [
                    "题目 ID",
                    "数据集",
                    "Top K",
                    "检索耗时（ms）",
                    "本地引擎（ms）",
                    "检索冷暖",
                    "答案生成（秒）",
                    "用户 E2E（秒）",
                    "自动判分（秒）",
                    "记忆构建（均摊，秒）",
                ],
                [
                    [
                        f"`{r['query_id']}`",
                        r["dataset_name"],
                        r["top_k"],
                        fmt_num(row_ret_ms(r), digits=1),
                        fmt_num(r.get("retrieval_local_ms"), digits=1),
                        fmt_ret_cache_label(r.get("retrieval_cache_state")),
                        fmt_num(r["stages_seconds"].get("answer"), digits=2),
                        fmt_num(row_user_e2e_s(r), digits=2),
                        fmt_num(r["stages_seconds"].get("judge"), digits=2),
                        fmt_num(r["stages_seconds"].get("history_build_allocated"), digits=2),
                    ]
                    for r in top_slow
                ],
            ),
            "",
            "## 6. LLM 缓存与 Embedding 缓存命中率统计",
            "",
            *md_table(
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
                        f"{fmt_num(ec['upstream_requests'])} 批 / "
                        f"{fmt_num(ec['upstream_items'])} 条",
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
            ),
            "",
            "### LLM 缓存分阶段统计",
            "",
            *md_table(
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
            ),
            "",
        ]
    )
    phase_specs = (("history_build", "记忆构建阶段"), ("query_eval", "题目评测阶段"))
    phase_rows = [
        [
            plbl,
            f"{fmt_num(lc['by_phase'][ph]['hits'])} / {fmt_num(lc['by_phase'][ph]['lookups'])}",
            fmt_pct(lc["by_phase"][ph]["hit_rate_percent"]),
            f"{fmt_num(ec['by_phase'][ph]['item_hits'])} / "
            f"{fmt_num(ec['by_phase'][ph]['item_lookups'])}",
            fmt_pct(ec["by_phase"][ph]["item_hit_rate_percent"]),
        ]
        for ph, plbl in phase_specs
    ]
    lines.extend(
        [
            "### 按执行阶段统计（LLM + Embedding）",
            "",
            *md_table(
                [
                    "执行阶段",
                    "LLM 命中 / 查询",
                    "LLM 命中率",
                    "Embedding 命中 / 查询（条）",
                    "Embedding 命中率",
                ],
                phase_rows,
            ),
            "",
        ]
    )
    return lines
