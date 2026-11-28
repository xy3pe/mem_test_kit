"""Aggregate audited upstream usage, SQLite lookups, input lengths and query outcomes."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from html import escape
import json
import math
import os
import re
import shlex
from pathlib import Path
import sqlite3
import tempfile
from zoneinfo import ZoneInfo


def read(path):
    return json.loads(path.read_bytes())


def lines(path):
    if path.exists():
        with path.open() as f:
            for line in f:
                if line.endswith("\n"):
                    yield json.loads(line)


def distribution(values):
    ordered = sorted(values)
    result = {"n": len(ordered), "mean": (sum(ordered) / len(ordered)) if ordered else None}
    for p in (50, 70, 90, 99):
        i = (len(ordered) - 1) * p / 100
        lo = math.floor(i)
        result[f"p{p}"] = (ordered[lo] + (ordered[math.ceil(i)] - ordered[lo]) * (i - lo)) if ordered else None
    return result


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        f.write(data)
    os.replace(f.name, path)


def public_error(value):
    text = re.sub(r"(?i)api_key:\s*[^ .]+", "API key", str(value))
    return re.sub(r"sk-[A-Za-z0-9_-]{8,}", "[redacted]", text)[:350]


def local_time(timestamp):
    if not timestamp:
        return None
    return datetime.fromisoformat(timestamp).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M:%S")


def table(head, rows):
    def cell(v):
        if v is None:
            return "—"
        if isinstance(v, float):
            return f"{v:,.2f}"
        return escape(str(v))
    return ("<div class=scroll><table><thead><tr>" + "".join(f"<th>{cell(v)}</th>" for v in head)
            + "</tr></thead><tbody>" + "".join("<tr>" + "".join(f"<td>{cell(v)}</td>" for v in row)
            + "</tr>" for row in rows) + "</tbody></table></div>")


def write_report(root, *, include=()):
    root = Path(root)
    attempts = [root] + [Path(i) for i in include]
    if len(set(p.resolve() for p in attempts)) != len(attempts):
        raise ValueError("Duplicate run in the report")
    if include:
        for filename in ("mini8-selection-manifest.json", "cache-deployment.json"):
            reference = read(root / filename)
            if any(read(run / filename) != reference for run in attempts[1:]):
                raise ValueError("Incompatible sample or model configuration: " + filename)
    canon = root / "artifacts/canonical"
    sources = read(root / "mini8-selection-manifest.json")["sources"]
    by_history, lengths = {}, defaultdict(lambda: defaultdict(list))
    for path in (canon / "histories").glob("*.json"):
        item = read(path)
        hist = item["history"]
        src = item["source_id"]
        by_history[hist["history_id"]] = src
        event_lengths = [len(e["content"]) for e in hist["events"]]
        lengths[src]["历史事件正文（字符）"].extend(event_lengths)
        lengths[src]["完整历史正文总长（字符）"].append(sum(event_lengths))
    for path in (canon / "queries").glob("*.json"):
        item = read(path)
        lengths[item["source_id"]]["问题正文（字符）"].append(len(item["query"]["question"]))
    stages = ("extract", "dedup.single", "dedup.batch", "merge", "query_rewrite", "answer", "judge", "embedding")
    counts = {src:{s:Counter() for s in stages} for src in sources}
    phase_cache = {src:{phase:{kind:Counter(hits=0,lookups=0) for kind in ("llm","vector")}
                        for phase in ("history_build","query_eval")} for src in sources}
    jobs, errors = [], []
    wire = Counter()
    prior_outputs = defaultdict(set)
    replay_check = Counter()
    for run in attempts:
        this_run_outputs = defaultdict(set)
        with closing(sqlite3.connect((run / "runtime/run_store.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as db:
            for job, kind, history, query, status, updated in db.execute(
                    "SELECT job_id,kind,history_id,query_id,status,updated_at FROM evaluation_jobs ORDER BY kind,history_id,query_id"):
                src = by_history[history]
                folder = run / "canonical-worker" / kind / job
                events = list(lines(folder / "history-events.jsonl"))
                progress = Counter(r["state"] for r in events)
                claim_path = run/"runtime/jobs"/(job+".json")
                claimed = read(claim_path)["job"].get("updated_at") if claim_path.is_file() else None
                ended = updated if status in {"succeeded","failed","blocked","cancelled"} else None
                elapsed = ((datetime.fromisoformat(ended) - datetime.fromisoformat(claimed)).total_seconds()
                           if claimed and ended else None)
                saved_cutoffs = {}
                for checkpoint in folder.glob("cutoff-*.json"):
                    saved = read(checkpoint)["row"]["evaluation"]
                    saved_cutoffs[str(saved["top_k"])] = saved["status"]
                jobs.append({"source":src, "kind":kind, "history":history, "query":query, "status":status,
                             "events":dict(progress), "last_event":events[-1]["event"] if events else None,
                             "directory":os.path.relpath(folder,root), "run":run.name, "started_at":claimed, "ended_at":ended, "wall_seconds":elapsed, "saved_cutoffs":saved_cutoffs})
                if (folder / "outcome.json").exists():
                    outcome = read(folder / "outcome.json")
                    if outcome.get("status") in {"failed","blocked"}:
                        errors.append([run.name,src,query or history,outcome.get("failure_class"),public_error(outcome.get("error",""))])
                for audit in lines(folder / "api_audit.jsonl"):
                    stage = audit.get("stage")
                    if audit.get("model") == "DeepSeek-V4.1-Flash-1017" and audit.get("status") == "success":
                        request_hash = audit.get("input_sha256")
                        output_hash = audit.get("output_sha256")
                        if request_hash and output_hash:
                            if audit.get("cache_status") == "hit" and request_hash in prior_outputs:
                                replay_check["matched_prior_request"] += 1
                                replay_check["matched_prior_assistant_text"] += int(output_hash in prior_outputs[request_hash])
                            this_run_outputs[request_hash].add(output_hash)
                        wire["successful_calls"] += 1
                        wire["max_tokens_65536"] += int(audit.get("max_tokens") == 65536)
                        detail = (audit.get("usage") or {}).get("completion_tokens_details") or {}
                        if "reasoning_tokens" in detail:
                            wire["calls_with_reasoning_usage"] += 1
                            wire["reported_reasoning_tokens"] += int(detail["reasoning_tokens"] or 0)
                    if stage and audit.get("event") == "model_call_attempt" and audit.get("status") == "error":
                        counts[src].setdefault(stage, Counter())["business_errors"] += 1
                for row in lines(folder / "cache-events.jsonl"):
                    s = row["stage"]
                    c = counts[src].setdefault(s,Counter())
                    bucket = phase_cache[src][kind]["vector" if s == "embedding" else "llm"]
                    for key in ("hits","lookups"):
                        bucket[key] += row.get(key,0)
                    c["requests"] += 1
                    if row.get("lookups",0):
                        c["requests_with_lookup"] += 1
                        c["fully_cached_requests"] += int(row["hits"] == row["lookups"] and row["status"] == 200)
                        c["partially_cached_requests"] += int(0 < row["hits"] < row["lookups"])
                    for k in ("upstream","hits","lookups","upstream_items"):
                        c[k] += row.get(k,0)
                    if row.get("upstream"):
                        u = row.get("usage",{})
                        c["unknown_usage"] += int("prompt_tokens" not in u or "completion_tokens" not in u) if s!="embedding" else 0
                        for k in ("prompt_tokens","completion_tokens","total_tokens"):
                            c[k] += u.get(k,0) or 0
                    c["errors"] += int(row["status"]!=200)
                    c["rate_limited"] += int(row["status"] == 429)
                    c["reasoning_violations"] += int(bool(row.get("reasoning_violation")))
                    if s!="embedding" and isinstance(row.get("prompt_length"),int):
                        lengths[src]["LLM 请求输入（prompt tokens）"].append(row["prompt_length"])
        for digest,outputs in this_run_outputs.items():
            prior_outputs[digest].update(outputs)
    statrows, distrows, dists = [], [], {}
    for src in sorted(sources):
        for stage,c in counts[src].items():
            for key in ("requests","upstream","prompt_tokens","completion_tokens","total_tokens","unknown_usage",
                        "hits","lookups","requests_with_lookup","fully_cached_requests","partially_cached_requests","errors","business_errors","upstream_items","rate_limited","reasoning_violations"):
                c.setdefault(key,0)
            hit = 100*c["hits"]/c["lookups"] if c["lookups"] else None
            c["hit_rate_percent"] = hit
            c["fully_cached_request_percent"] = (100*c["fully_cached_requests"]/c["requests_with_lookup"]
                                                 if c["requests_with_lookup"] else None)
            statrows.append([src,stage,c["requests"],c["upstream"],c["prompt_tokens"],c["completion_tokens"],
                             c["total_tokens"],c["unknown_usage"],c["hits"],c["lookups"],hit,c["errors"],c["business_errors"]])
        dists[src] = {}
        for name in ("LLM 请求输入（prompt tokens）","历史事件正文（字符）","完整历史正文总长（字符）","问题正文（字符）"):
            result = distribution(lengths[src][name])
            dists[src][name] = result
            distrows.append([src,name,*result.values()])
    scores = {}
    score_runs = {}
    for run in attempts:
        for path in (run / "artifacts/canonical/query-results").glob("*.json"):
            for k,row in read(path)["cutoffs"].items():
                e = row["evaluation"]
                key = (e["source_id"], e["query_id"], int(k))
                if key in scores and scores[key][3] == "succeeded":
                    continue
                scores[key] = [*key, e["status"],e["primary_metric_name"],e["primary_metric_value"]]
                score_runs[key] = run.name
                if row.get("error"):
                    errors.append([run.name,e["source_id"],f"{e['query_id']} @ {k}",row.get("error_class"),public_error(row["error"])])
    for job in reversed(jobs):
        if job["kind"] != "query_eval":
            continue
        for k in (10,20,50,100,200):
            key = (job["source"],job["query"],k)
            if key not in scores:
                state = "missing_artifact" if job["status"] == "succeeded" else job["status"]
                scores[key] = [*key,state,None,None]
                score_runs[key] = job["run"]
    cutoffs = [row + [score_runs[key]] for key,row in sorted(scores.items())]
    status_counts = dict(Counter(row[3] for row in cutoffs))
    filenames = ("campaign-metrics.json","campaign-report.html") if include else ("daily-metrics.json","daily-report.html")
    phase_rows = []
    for src,phases in sorted(phase_cache.items()):
        for phase, kinds in phases.items():
            values = []
            for cache in kinds.values():
                percent = 100*cache["hits"]/cache["lookups"] if cache["lookups"] else None
                cache["hit_rate_percent"] = percent
                values.extend([cache["hits"],cache["lookups"],percent])
            phase_rows.append([src,phase,*values])
    cutoff_summary = []
    for source in sorted(sources):
        for depth in (10,20,50,100,200):
            scheduled = [r for r in cutoffs if r[0] == source and r[2] == depth]
            metrics = defaultdict(list)
            for r in scheduled:
                if r[3] == "succeeded" and r[5] is not None:
                    metrics[r[4]].append(r[5])
            if not metrics:
                cutoff_summary.append([source,depth,None,0,len(scheduled),None])
            for metric_name,values in sorted(metrics.items()):
                cutoff_summary.append([source,depth,metric_name,len(values),len(scheduled),sum(values)/len(values)])
    source_summary = {}
    for src in sources:
        cs = [c for stage,c in counts[src].items() if stage!="embedding"]
        vec = counts[src]["embedding"]
        values = {key:sum(c[key] for c in cs) for key in
                  ("requests","upstream","prompt_tokens","completion_tokens","total_tokens","hits","lookups","unknown_usage")}
        values.update(score_status=dict(Counter(row[3] for row in cutoffs if row[0]==src)),
                      vector_hits=vec["hits"],vector_lookups=vec["lookups"])
        source_summary[src] = values
    snapshot = {"generated_at":datetime.now().astimezone().isoformat(timespec="seconds"),
                "run":read(root/"mini8-run.json"),"attempts":[r.name for r in attempts],
                "attempt_metadata":[{"directory":os.path.relpath(r,root),"identity":read(r/"mini8-run.json"),
                                     "config":read(r/"cache-deployment.json") if (r/"cache-deployment.json").exists() else {}}
                                    for r in attempts],"status_counts":status_counts,
                "cross_run_replay":dict(replay_check),"score_by_cutoff":cutoff_summary,"cache_by_phase":phase_cache,"wire_audit":dict(wire),"datasets":source_summary,"stages":counts,"input_distributions":dists,"jobs":jobs,"errors":errors,"scores":cutoffs}
    save(root/filenames[0],json.dumps(snapshot,ensure_ascii=False,indent=2)+"\n")
    totals=Counter()
    for src in counts.values():
        for s,c in src.items():
            if s!="embedding":
                for k in ("requests","upstream","total_tokens","unknown_usage"):
                    totals[k]+=c[k]
    chunks = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Agent Memory 抽样日报</title><style>body{font:15px/1.65 Inter,system-ui,sans-serif;margin:32px auto;padding:0 22px;max-width:1200px;color:#183337}h1,h2{line-height:1.3}h2{margin:32px 0 8px}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}td,th{border-bottom:1px solid #cedcd9;padding:5px 8px;text-align:left}th{background:#eaf3f0}.scroll{overflow:auto}small{color:#4f6666}</style><main>',
              "<h1>Agent Memory 四集抽样日报</h1>", f"<p>{escape(root.name)} · {snapshot['generated_at']} · 模型 DeepSeek-V4.1-Flash-1017 · 输出上限 65,536 · 关闭思考</p>",
              f"<p>计划 {len(cutoffs)//5} 题 × 5 档。评分状态 {escape(str(snapshot['status_counts']))}。评测内 LLM 调用 {totals['requests']:,} 次，上游实发 {totals['upstream']:,} 次，已报告 {totals['total_tokens']:,} token。未返回完整 usage 的上游调用 {totals['unknown_usage']} 次。</p>",
              f"<p>成功 LLM 调用中，审计记录输出上限为 65,536 的有 {wire['max_tokens_65536']:,} / {wire['successful_calls']:,} 次；{wire['calls_with_reasoning_usage']:,} 次返回了推理用量明细，合计 {wire['reported_reasoning_tokens']:,} 个推理 token。</p>",
              "<h2>评测集汇总</h2>", table(["评测集","评分状态","LLM 调用","LLM 实发","输入 token","输出 token","总 token","LLM 命中 / 查库","向量命中 / 查库"],
                  [[name,str(c["score_status"]),c["requests"],c["upstream"],c["prompt_tokens"],c["completion_tokens"],c["total_tokens"],
                    f'{c["hits"]} / {c["lookups"]}',f'{c["vector_hits"]} / {c["vector_lookups"]}'] for name,c in sorted(source_summary.items())]),
              "<h2>各集、各阶段的用量和本地缓存</h2><p>LLM 按请求计，向量命中率按输入文本计；分母为实际查询 SQLite 的次数。调用次数含重试，实发 token 仅汇总上游实际返回的 usage，缓存回放的原始 usage 排除。网络错误列按 HTTP 或传输故障计，业务错误列按模型调用审计的失败尝试计；同一次失败可能出现在两列。零分母用 — 表示。端点兼容性探针及本地向量健康探针排除。</p>",
              table(["评测集","阶段","调用","实发","输入 token","输出 token","总 token","用量缺失","命中","查库","命中率 %","网络错误","业务错误"],statrows),
              "<h2>历史建库与题目评测的缓存命中率</h2>",
              table(["评测集","执行阶段","LLM 命中","LLM 查库","LLM 命中率 %","向量命中","向量输入","向量命中率 %"],phase_rows),
              "<h2>向量批次复用</h2><p>整批命中无需访问 Ollama。部分命中时只提交缺失的不同文本，并按原顺序还原整批向量。</p>",
              table(["评测集","查库批次","整批命中","部分命中","整批命中率 %","提交上游的文本数"],
                    [[src,c["requests_with_lookup"],c["fully_cached_requests"],c["partially_cached_requests"],c["fully_cached_request_percent"],c["upstream_items"]]
                     for src in sorted(sources) for c in [counts[src]["embedding"]]]),
              "<h2>输入长度分布</h2><p>LLM 行使用实际请求（含回放、重试）可取得的 prompt_tokens；无用量的调用排除。语料行按 Unicode 字符计，不含格式包装；完整历史按事件正文求和。百分位使用线性插值。</p>",
              table(["评测集","样本单位","样本数","均值","P50","P70","P90","P99"],distrows),
              "<h2>每个检索深度的样本成绩</h2><p>均值只计有有效评分的题目，未覆盖项单列。不同数据集按各自原生指标评分。</p>",
              table(["评测集","检索深度","原生指标","有效题数","计划题数","均值"],cutoff_summary),
              "<h2>逐题五档评分</h2>",table(["评测集","题目","检索深度","状态","指标","分数","来源运行"],cutoffs),
              "<h2>阶段与接续位置</h2>",table(["运行","评测集","阶段","历史 / 题目","状态","开始（北京时间）","结束（北京时间）","耗时（秒）","已写事件","最后记录事件","已保存评分档位"],
              [[j["run"],j["source"],j["kind"],j["query"] or j["history"],j["status"],local_time(j["started_at"]),local_time(j["ended_at"]),j["wall_seconds"],j["events"].get("written",0),j["last_event"],", ".join(f"{k} ({v})" for k,v in sorted(j["saved_cutoffs"].items(), key=lambda item:int(item[0])))] for j in jobs]),
              "<p>run_store.sqlite3 保存调度状态，成功历史的封存产物和已完成的题目留在 artifacts/canonical 下。各 worker 的 history-events.jsonl、cache-events.jsonl 和 api_audit.jsonl 记录历史写入、缓存及模型调用。中断的未封存历史应在新运行命名空间重建；相同的模型及向量输入仍能命中 data1 上的缓存。</p>",
              "<h2>失败与跳过</h2>",table(["运行","评测集","对象","类别","原因"],errors) if errors else "<p>暂无已记录的任务错误。</p>",
              f'<p><a href="{filenames[0]}">结构化数据</a> · <a href="run-status.md">运行记录</a> · <a href="mini8-selection-manifest.json">固定样本</a></p></main></html>']
    detail_links = []
    for attempt in attempts:
        href = os.path.relpath(attempt/"run-status.md", root)
        detail_links.append(f'<a href="{escape(href)}">{escape(attempt.name)} 状态</a>')
        if (attempt/"report.md").is_file():
            native = os.path.relpath(attempt/"report.md",root)
            detail_links.append(f'<a href="{escape(native)}">{escape(attempt.name)} 原生评分</a>')
    if (root/"preflight-usage.json").is_file():
        probes = read(root/"preflight-usage.json")
        detail_links.append(f'<a href="preflight-usage.json">兼容性验证 · {len(probes["probes"])} 次 · {probes["total_reported_tokens"]} token（另计）</a>')
    if (root/"campaign-phase.json").is_file():
        detail_links.append('<a href="campaign-phase.json">接续阶段</a>')
    if replay_check["matched_prior_request"]:
        n = replay_check["matched_prior_request"]
        matched = replay_check["matched_prior_assistant_text"]
        chunks.insert(-1, f"<p>跨运行回放核对：{n} 次 LLM 缓存命中可与较早运行按完整输入哈希直接配对，其中 {matched} 次助手回复正文哈希一致。仅 UUID 规范化后相同的请求不纳入此项核对。</p>")
    chunks.insert(-1,"<p>"+" · ".join(detail_links)+"</p>")
    env_dir = root.parent.parent / "env"
    command = [str(env_dir/"venv/bin/python"), "-B", str(env_dir/"daily_metrics.py"), str(root)]
    for attempt in attempts[1:]:
        command.extend(["--include", str(attempt)])
    chunks.insert(-1,"<h2>接续与离线重建报告</h2><p>以下命令只读取已有记录并重建 HTML 和 JSON，无需模型密钥。</p><pre style='overflow:auto'><code>"+
                  escape(shlex.join(command))+"</code></pre><p>评分任务在每个检索深度保存 cutoff 文件。相同运行、题目、方法及检索输入可复用成功档位；任务租约、三个后端和历史封存记录需要同步保留。限流恢复任务只选择原先失败的历史，汇总时每道题每个档位只计一次，真实用量则覆盖全部尝试。</p>")
    save(root/filenames[1],"\n".join(chunks))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--include", action="append", type=Path, default=[])
    args = parser.parse_args()
    write_report(args.run_directory, include=args.include)
