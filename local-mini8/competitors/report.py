"""Build the offline eight-question comparison from sealed native results and usage receipts."""
from collections import Counter, defaultdict
from datetime import datetime
from html import escape
import json
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from daily_metrics import distribution, read, save

BASE = Path("/Volumes/data1/agent-memory-daily-bench/reports")
FROZEN = BASE / "2026-11-27-v41-mini8-warm"
AGENT = BASE / "2026-11-27-v41-mini8-warm-transport"
ROOT = BASE / "2026-11-27-mini8-competitors"
SYSTEMS = ("Agent Memory", "Resurface", "mnemotree")
K_VALUES = (10, 20, 50, 100, 200)
DATASETS = {"beam": "BEAM", "locomo_refined": "LoCoMo Refined", "longmemeval": "LongMemEval", "personamem": "PersonaMem"}
PHASES = {"history": "灌历史", "retrieval": "检索", "answer": "作答", "judge": "判分"}
NATIVE_PHASE = {"extract": "history", "dedup.single": "history", "dedup.batch": "history",
                "merge": "history", "query_rewrite": "retrieval", "answer": "answer", "judge": "judge"}
REPOS = {"Resurface": "lilysttail/Resurface", "mnemotree": "kurcontko/mnemotree"}
FIELDS = ("requests", "upstream", "hits", "lookups", "prompt_tokens", "completion_tokens", "total_tokens", "unknown_usage", "errors")


def records(path):
    with path.open() as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def clean(value):
    return re.sub(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)", "•••-••-••••", value or "")


def outcome(judge, answer, actual_k):
    return {"status": "succeeded", "answer": clean(answer), "rationale": clean(judge["rationale"]),
            "metric": judge["primary_metric_name"], "score": judge["primary_metric_value"],
            "passed": judge["passed"], "actual_k": int(actual_k)}


def fresh():
    return Counter({field: 0 for field in FIELDS})


def quality(rows):
    valid = [r for r in rows if r["status"] == "succeeded"]
    binary = [r["passed"] for r in valid if r["passed"] is not None]
    rubric = [r["score"] for r in valid if r["metric"] == "beam_rubric_mean"]
    assert len(binary) + len(rubric) == len(valid)
    return {"succeeded": len(valid), "planned": len(rows), "binary_correct": sum(binary), "binary_count": len(binary),
            "beam_mean": sum(rubric) / len(rubric) if rubric else None, "beam_count": len(rubric)}


def collect():
    old = read(FROZEN / "warm-cache-comparison.json")
    deployment = read(FROZEN / "cache-deployment.json")
    assert deployment == read(AGENT / "cache-deployment.json")
    selection = old["selection_digest"]
    expected_history = {}
    for path in (FROZEN / "artifacts/canonical/histories").glob("*.json"):
        hist = read(path)["history"]
        expected_history[hist["history_id"]] = len(hist["events"])
    questions = [{k: v for k, v in q.items() if k != "cutoffs"} for q in old["questions"]]
    by_id = {q["query"]: q for q in questions}
    assert len(by_id) == 8 and len(expected_history) == 5
    for q in questions:
        q["results"] = {system: {} for system in SYSTEMS}
    expected = {(qid, k) for qid in by_id for k in K_VALUES}
    systems = {}
    for system in SYSTEMS:
        phases = {s: {phase: fresh() for phase in PHASES} for s in DATASETS}
        vectors = {s: fresh() for s in DATASETS}
        hist, evidence = [], {}
        lengths = defaultdict(list)
        if system == SYSTEMS[0]:
            raw = read(AGENT / "daily-metrics.json")
            assert read(AGENT / "mini8-selection-manifest.json")["selection_digest"] == selection
            for src, stages in raw["stages"].items():
                for name, row in stages.items():
                    bucket = vectors[src] if name == "embedding" else phases[src][NATIVE_PHASE[name]]
                    bucket.update({field: row[field] for field in FIELDS})
            for path in (AGENT / "artifacts/canonical/query-results").glob("*.json"):
                for depth, item in read(path)["cutoffs"].items():
                    ev = item["evaluation"]
                    assert ev["status"] == "succeeded" and ev["primary_metric_value"] == item["judge"]["primary_metric_value"]
                    out = by_id[ev["query_id"]]["results"][system]
                    assert int(depth) not in out
                    out[int(depth)] = outcome(item["judge"], item["answer"]["answer"], ev["metrics"]["retrieved_context_count"])
            input_stats = {s: raw["input_distributions"][s]["LLM 请求输入（prompt tokens）"] for s in DATASETS}
            audit = raw["wire_audit"]
            identity = {"selection": selection, "run": AGENT.name}
        else:
            folder = ROOT / system
            identity = read(folder / "identity.json")
            assert identity["selection"] == selection and list(K_VALUES) == identity["cutoffs"]
            hist = [read(p) for p in sorted(folder.glob("history-*.json"))]
            assert {h["history"]: h.get("events") for h in hist if h["status"] == "complete"} == expected_history
            for path in folder.glob("evidence-*.json"):
                item = read(path)
                assert item["status"] == "complete"
                evidence[item["query"]] = len(item["hits"])
            assert set(evidence) == set(by_id)
            audit = Counter()
            for path in folder.glob("scores/*/*/result.json"):
                row = read(path)
                src, k, qid = row["source"], row["depth"], row["query"]
                assert by_id[qid]["source"] == src and k not in by_id[qid]["results"][system]
                if row["status"] == "succeeded":
                    assert row["actual_k"] == min(k, evidence[qid])
                    value = outcome(row["judge"], row["answer"], row["actual_k"])
                else:
                    value = {key: row.get(key) for key in ("status", "error", "actual_k")}
                by_id[qid]["results"][system][k] = value
                ledger = path.with_name("cache-events.jsonl")
                for ev in records(ledger) if ledger.exists() else ():
                    c = phases[src][ev["stage"]]
                    c["requests"] += 1
                    for f in ("upstream", "hits", "lookups"):
                        c[f] += ev.get(f, 0)
                    c["errors"] += int(ev["status"] != 200)
                    if isinstance(ev.get("prompt_length"), int):
                        lengths[src].append(ev["prompt_length"])
                    if ev["upstream"]:
                        u = ev.get("usage", {})
                        c["unknown_usage"] += int("prompt_tokens" not in u or "completion_tokens" not in u)
                        for f in ("prompt_tokens", "completion_tokens", "total_tokens"):
                            c[f] += u.get(f, 0)
                audit_file = path.with_name("api_audit.jsonl")
                for ev in records(audit_file) if audit_file.exists() else ():
                    if ev["status"] != "success":
                        continue
                    assert ev["model"] == deployment["model"]
                    audit["successful_calls"] += 1
                    audit["max_tokens_65536"] += int(ev["max_tokens"] == 65536)
                    detail = ev["usage"].get("completion_tokens_details") or {}
                    audit["calls_with_reasoning_usage"] += int("reasoning_tokens" in detail)
                    audit["reported_reasoning_tokens"] += detail.get("reasoning_tokens", 0)
            for ev in records(folder / "embedding.jsonl"):
                c = vectors[ev["source"]]
                c["upstream"] += 1
                c["requests"] += 1
                c["errors"] += int(ev["status"] != 200)
                c["unknown_usage"] += int("total_tokens" not in ev["usage"])
                c["total_tokens"] += ev["usage"].get("total_tokens", 0)
                c["prompt_tokens"] += ev["usage"].get("prompt_tokens", 0)
                c[ev["stage"] + "_requests"] += 1
                c[ev["stage"] + "_tokens"] += ev["usage"].get("total_tokens", 0)
            input_stats = {s: distribution(lengths[s]) for s in DATASETS}
        assert {(q["query"], k) for q in questions for k in q["results"][system]} == expected
        assert audit["successful_calls"] == audit["max_tokens_65536"] == audit["calls_with_reasoning_usage"]
        assert audit["reported_reasoning_tokens"] == 0
        totals = fresh()
        for dataset_phases in phases.values():
            for counter in dataset_phases.values():
                totals.update(counter)
        rows = [q["results"][system][k] for q in questions for k in K_VALUES]
        systems[system] = {"identity": identity, "llm": totals, "by_dataset_phase": phases, "embedding": vectors,
                           "prompt_lengths": input_stats, "quality": quality(rows), "audit": audit,
                           "quality_by_k": {k: quality([q["results"][system][k] for q in questions]) for k in K_VALUES},
                           "quality_by_dataset": {s: quality([q["results"][system][k] for q in questions if q["source"] == s for k in K_VALUES]) for s in DATASETS},
                           "completed_histories": hist, "returned_evidence": evidence}
    return {"generated_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
            "selection_digest": selection, "history_events": expected_history,
            "llm_configuration": {k: deployment[k] for k in ("endpoint", "model", "max_tokens", "thinking")},
            "temperature": 0, "systems": systems, "questions": questions}


def fmt(value):
    if value is None:
        return "—"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.3f}".rstrip("0").rstrip(".")
    return escape(str(value))


def table(head, rows):
    return ('<div class="scroll"><table><thead><tr>' + ''.join(f'<th scope="col">{escape(x)}</th>' for x in head)
            + '</tr></thead><tbody>' + ''.join('<tr>' + ''.join(f'<td>{fmt(x)}</td>' for x in row) + '</tr>' for row in rows)
            + '</tbody></table></div>')


def binary(x):
    return f"{x['binary_correct']}/{x['binary_count']}" if x['binary_count'] else "—"


def label(r):
    if r["status"] != "succeeded":
        return "未评分"
    if r["passed"] is None:
        return fmt(r["score"])
    return "对" if r["passed"] else "错"


def bulleted(lines):
    return "<ul>" + "".join("<li>" + escape(clean(x)) + "</li>" for x in lines) + "</ul>"


def html(data):
    systems = data["systems"]
    qs = data["questions"]
    base_cost = systems["Agent Memory"]["llm"]["total_tokens"]
    parts = ['''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>八题记忆评测 · 三个工程对比</title><style>
:root{color-scheme:light;--ink:#183147;--accent:#075d61;--line:#d2dde0;--muted:#496171}
*{box-sizing:border-box}body{margin:0;background:#f5f7f6;color:var(--ink);font:15px/1.6 system-ui,sans-serif}main{max-width:1240px;padding:36px clamp(12px,4vw,54px) 64px;margin:auto;background:white}header{border-bottom:4px solid var(--accent);padding:8px 0 19px}h1{font-size:clamp(26px,5vw,41px);line-height:1.2;margin:8px 0}h2{font-size:23px;margin:32px 0 8px}h3{font-size:17px}p{margin:7px 0 14px}small,nav{color:var(--muted)}nav{display:flex;flex-wrap:wrap;gap:18px;margin:15px 0}a{color:var(--accent)}.scroll{overflow-x:auto;margin:8px 0 16px}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}th,td{text-align:left;border-bottom:1px solid var(--line);padding:7px 9px;vertical-align:top}th{background:#eaf2f1;color:#153d42;white-space:nowrap}tbody tr:nth-child(even){background:#f7f9f9}td{overflow-wrap:anywhere}details{margin:8px 0;border:1px solid var(--line);border-radius:5px;padding:8px 12px}summary{cursor:pointer;color:var(--accent);font-weight:650}li{margin:5px 0}.answer{padding:6px 14px;border-left:3px solid var(--line);white-space:pre-wrap;overflow-wrap:anywhere}.judge{color:var(--muted);overflow-wrap:anywhere}.qid{overflow-wrap:anywhere}code{font-size:.92em}@media print{main{max-width:none;padding:0}.scroll{overflow:visible}nav{display:none}}
</style><main><header><small>Daily 评测　/　2026 年 11 月 27 日</small><h1>八道题，三套记忆工程</h1>
<p>同一批历史、问题和评分协议。从原生记忆库检索证据，再用同一模型作答。六道题判断对错，另外两道 BEAM 题按评分要点给 0–1 分。</p></header>
<nav><a href="#cost">总览</a><a href="#accuracy">逐题对照</a><a href="#answers">完整回答</a><a href="#stage">分阶段用量</a><a href="#method">实验口径</a></nav>
<h2 id="cost">总用量与答题表现</h2>''']
    rows = []
    for name, s in systems.items():
        q, t = s["quality"], s["llm"]
        rows.append([name, f"{q['succeeded']}/{q['planned']}", binary(q), q["beam_mean"], t["upstream"], t["prompt_tokens"],
                     t["completion_tokens"], t["total_tokens"], "基准" if name == SYSTEMS[0] else f"{(1-t['total_tokens']/base_cost)*100:.1f}%"])
    parts += [table(["工程","已评分","二元题正确 / 已评","BEAM 均分","实际 LLM 请求","输入 token","输出 token","总 token","较基准少用"],rows),
              "<p>每题分别取 Top 10、20、50、100、200。六道二元题共 30 次判定，两道 BEAM 题共 10 个分数。各档重复评同一题。实际 token 来自上游回复，包含服务端提示缓存命中的输入。SQLite 直接回放的回复用量为零，本地向量用量单列。</p>",
              "<h3>各检索深度的评分</h3>"]
    rows = []
    for k in K_VALUES:
        row = [f"Top {k}"]
        for s in systems.values():
            q = s["quality_by_k"][k]
            row += [binary(q), q["beam_mean"]]
        rows.append(row)
    parts.append(table(["深度"]+[f"{n} · {m}" for n in SYSTEMS for m in ("二元题","BEAM 均分")],rows))
    parts.append('<h2 id="accuracy">八题的逐档结果</h2><p>每格从左到右依次是 Agent Memory / Resurface / mnemotree。BEAM 的数值越高，表示回答覆盖的评分要点越充分。</p>')
    parts.append(table(["测试集","问题"]+[f"Top {k}" for k in K_VALUES],
                       [[DATASETS[q["source"]],q["title"]]+[" / ".join(label(q["results"][n][k]) for n in SYSTEMS) for k in K_VALUES] for q in qs]))
    parts.append('<h2 id="answers">参考答案、实际回答与判分理由</h2><p>展开题目后可查看三个工程在每一档的答案及实际送入模型的证据条数。社保号样例已遮盖。</p>')
    for q in qs:
        parts += [f'<details class="question"><summary>{escape(DATASETS[q["source"]])} · {escape(q["title"])}</summary>',
                  f'<small class="qid">{escape(q["query"])}</small><p>{escape(clean(q["question"]))}</p>']
        if q["options"]:
            parts += ["<h3>选项</h3>",bulleted([f"{chr(65+i)}. {v}" for i,v in enumerate(q["options"])]),
                      f'<p>正确选项 <strong>{escape(q["correct_option"])}</strong></p>']
        parts += ["<h3>参考答案</h3>",bulleted(q["references"])]
        if q["rubric"]:
            parts += ["<h3>评分要点</h3>",bulleted(q["rubric"])]
        for k in K_VALUES:
            parts.append(f'<details><summary>Top {k}　{" / ".join(label(q["results"][n][k]) for n in SYSTEMS)}</summary>')
            for name in SYSTEMS:
                r = q["results"][name][k]
                parts += [f'<h3>{escape(name)} · {label(r)} · {fmt(r.get("actual_k"))} 条证据</h3>',
                          f'<p class="answer">{escape(r.get("answer") or r.get("error") or "—")}</p>',
                          f'<p class="judge">{escape(r.get("rationale") or "—")}</p>']
            parts.append("</details>")
        parts.append("</details>")
    parts.append('<h2 id="stage">实际 LLM 用量花在哪一步</h2>')
    rows = []
    for phase, phase_title in PHASES.items():
        row = [phase_title]
        for s in systems.values():
            row.extend(sum(by_phase[phase][f] for by_phase in s["by_dataset_phase"].values())
                       for f in ("upstream", "total_tokens"))
        rows.append(row)
    parts.append(table(["阶段"] + [f"{n} · {v}" for n in SYSTEMS for v in ("实际请求", "token")], rows))
    parts.append("<h3>各测试集的成绩与用量</h3>")
    parts.append(table(["测试集","工程","二元题","BEAM 均分","实际请求","输入 token","输出 token","总 token"],
                       [[DATASETS[src],n,binary(s["quality_by_dataset"][src]),s["quality_by_dataset"][src]["beam_mean"]]
                        +[sum(t[x] for t in s["by_dataset_phase"][src].values()) for x in ("upstream","prompt_tokens","completion_tokens","total_tokens")]
                        for src in DATASETS for n,s in systems.items()]))
    for src, title in DATASETS.items():
        rows = []
        for n,s in systems.items():
            for phase,title2 in PHASES.items():
                c = s["by_dataset_phase"][src][phase]
                rate = f"{c['hits']}/{c['lookups']} ({c['hits']/c['lookups']:.1%})" if c["lookups"] else "—"
                rows.append([n,title2,c["requests"],c["upstream"],c["prompt_tokens"],c["completion_tokens"],c["total_tokens"],rate,c["unknown_usage"],c["errors"]])
        parts += [f"<details><summary>{title} · 阶段明细</summary>",
                  table(["工程","阶段","调用尝试","实际请求","输入 token","输出 token","总 token","SQLite 命中 / 查找","用量缺失","传输错误"],rows),"</details>"]
    rows = []
    for src in DATASETS:
        for n,s in systems.items():
            d = s["prompt_lengths"][src]
            rows.append([DATASETS[src],n]+[round(d[k],1) if d[k] is not None else None for k in ("n","mean","p50","p70","p90","p99")])
    parts += ["<details><summary>LLM 输入长度分布</summary><p>按有输入长度记录的调用尝试计算，含 SQLite 回放。单位为 prompt token。</p>",
              table(["测试集","工程","次数","均值","P50","P70","P90","P99"],rows),"</details>",
              "<h3>本地 BGE-M3 向量用量</h3><p>按向量服务实收请求和返回的 token 计。单次请求可以包含多条文本。</p>"]
    rows = [[DATASETS[src],n,t["upstream"],t["total_tokens"],t["errors"]] for src in DATASETS for n,s in systems.items() for t in [s["embedding"][src]]]
    rows += [["合计",n]+[sum(c[f] for c in s["embedding"].values()) for f in ("upstream","total_tokens","errors")] for n,s in systems.items()]
    parts += [table(["测试集","工程","实际向量请求","本地向量 token","传输错误"],rows),'<h2 id="method">实验口径与复核</h2>']
    ev_count = sum(data["history_events"].values())
    parts.append(f'<p>四套测试集各抽固定的两题，复用五份历史，共 {ev_count:,} 条事件。两个竞品均从空记忆库灌入历史。每份历史单独隔离，保留消息、时间与会话顺序。PersonaMem 有一条系统消息，两个竞品均用带 [system] 前缀的用户消息表示。检索时只给题目，选项和参考答案由原作答或评分协议在相应阶段使用。</p>')
    parts.append('<p>作答与模型判分共用 DeepSeek-V4.1-Flash-1017，OpenAI 兼容接口，temperature 0，输出上限 65,536，关闭思考。PersonaMem 按选项直接判分。另三套沿用各自原评分协议，一次答案可能需要多次裁判调用。两竞品从独立的空响应缓存起跑，同一工程内相同请求可回放。</p>')
    parts.append('<p>Agent Memory 引用同题热缓存实验中完整成功的一次。其灌历史包括抽取、去重和合并，检索含查询改写。前一轮若把中断尝试也算入，共实发 8,342 次、已知 15,060,354 token。两竞品按下述原生配置灌历史和检索，生成式 LLM 用量发生在作答或判分阶段。</p>')
    parts.append('<p>Resurface 使用原生关键词、向量及邻居检索，关闭重排和词干化。mnemotree 使用原生分块及混合检索，保留 8,000 token 的证据预算及 100 项上限。两者均连接本地 BGE-M3（1,024 维）。每题各检索一次，再取排序结果的前 K 项。后几档可能使用同一批证据并命中响应缓存。</p>')
    lns = ['<a href="competition-metrics.json">下载明细 JSON</a>',
           f'<a href="../{AGENT.name}/daily-report.html">Agent Memory 完整运行</a>',
           f'<a href="../{FROZEN.name}/warm-cache-comparison.html">前两轮缓存对照</a>']
    for n,p in REPOS.items():
        ref=systems[n]["identity"]["commit"]
        lns.append(f'<a href="https://github.com/{p}/tree/{ref}">{n} · {ref[:8]}</a>')
    parts.append('<p>两竞品的分阶段记录均保存在本报告同目录，以工程名分开。各目录的 <code>progress.jsonl</code> 记录历史写入进度，<code>embedding.jsonl</code> 保存向量用量。<code>scores/</code> 中按题和检索深度保存实际调用记录及评分。</p>')
    parts += ['<p>'+'　·　'.join(lns)+'</p>',
              f'<small class="qid">选题 SHA-256　{escape(data["selection_digest"])}<br>生成于 {escape(data["generated_at"])}（上海）</small></main></html>']
    return "\n".join(parts)


if __name__ == "__main__":
    report = collect()
    save(ROOT / "competition-metrics.json", json.dumps(report, ensure_ascii=False, indent=2)+"\n")
    save(ROOT / "competition-report.html", html(report))
    for name, item in report["systems"].items():
        print(name, item["quality"], dict(item["llm"]))
