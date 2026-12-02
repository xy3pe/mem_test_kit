"""Compare two finished, identical mini8 selections using persisted transport and scheduler records."""
import argparse
from bisect import bisect_right
import ast
import hashlib
from collections import Counter, defaultdict
from datetime import datetime, timezone
from html import escape
import json
import os
from pathlib import Path
import re
import statistics
import tempfile

NAMES = {"beam": "BEAM", "locomo_refined": "LoCoMo Refined", "longmemeval": "LongMemEval", "personamem": "PersonaMem"}
PHASES = {"history_build": "历史写入", "query_eval": "检索与评分"}
STAGES = {"extract": "历史抽取", "dedup.single": "单条去重", "dedup.batch": "批量去重", "merge": "合并",
          "query_rewrite": "查询改写", "answer": "作答", "judge": "裁判", "embedding": "向量"}
CUTOFFS = (10, 20, 50, 100, 200)
QUESTION_TITLES = {
    "beam:100k:1:contradiction_resolution:1": "是否已集成 Flask-Login",
    "beam:100k:1:summarization:1": "预算应用的安全与数据库改进",
    "conv-42#q0051": "Nate 赢得《无畏契约》大赛的日期",
    "conv-42#q0111": "Nate 到 2022 年 7 月 10 日赢过几场比赛",
    "0ddfec37": "收藏头三个月增加了几个签名棒球",
    "e3fc4d6e": "核聚变文章提到的总统首席科技顾问",
    "persona:55:query:3": "给远方朋友寄什么礼物",
    "persona:55:query:28": "如何在认证表格中填写社保号",
}


def read(path):
    return json.loads(path.read_bytes())


def records(path):
    if path.exists():
        with path.open() as stream:
            yield from map(json.loads, stream)


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        stream.write(data)
    os.replace(stream.name, path)


def report_file(root):
    candidate = root / "campaign-metrics.json"
    return candidate if candidate.is_file() else root / "daily-metrics.json"


def percent(n, d):
    return 100 * n / d if d else None


def savings(a, b):
    return {"baseline": a, "warm": b, "saved": a-b, "saved_percent": percent(a-b, a)}


def interval_union(intervals):
    total = 0
    end = None
    for left, right in sorted(intervals):
        if end is None or left > end:
            total += (right - left).total_seconds()
        elif right > end:
            total += (right - end).total_seconds()
        end = right if end is None else max(end, right)
    return total


def usage(row, data):
    is_vector = row["stage"] == "embedding"
    prefix = "vec_" if is_vector else "llm_"
    data[prefix+"lookups"] += row["lookups"]
    data[prefix+"hits"] += row["hits"]
    data[prefix+"upstream"] += row["upstream"]
    if not is_vector and row["upstream"]:
        u = row.get("usage") or {}
        data["unknown_usage"] += int("prompt_tokens" not in u or "completion_tokens" not in u)
        for k in ("total_tokens", "prompt_tokens", "completion_tokens"):
            data[k] += u.get(k) or 0
        data["http_429"] += int(row["status"] == 429)


def written_intervals(folder, source, history, seen):
    opened = {}
    intervals=[]
    for row in records(folder/"history-events.jsonl"):
        event=row["event"]
        timestamp=datetime.fromisoformat(row["timestamp"])
        if row["state"]=="started":
            opened[event]=timestamp
        elif row["state"]=="written" and event in opened:
            key=(source,history,event)
            if key not in seen:
                seen[key]=Counter(written=1,job_seconds=row["wall_ms"]/1000)
                intervals.append((opened[event],timestamp,seen[key]))
            del opened[event]
    intervals.sort(key=lambda row:row[0])
    if any(a[1]>b[0] for a,b in zip(intervals,intervals[1:])):
        raise ValueError("Overlapping history event boundaries")
    return [i[0] for i in intervals],intervals


def analyze(root):
    metrics_path = report_file(root)
    d = read(metrics_path)
    attempts = [root.parent/name for name in d["attempts"]]
    terminal = [read(p/"runtime/canonical-launcher.json") for p in attempts]
    started = datetime.fromisoformat(re.search(r"开始时间\s+(\S+)", (root/"run-status.md").read_text())[1])
    finished = max(datetime.fromisoformat(t["finished_at"]) for t in terminal)
    by_stage, by_phase, by_job, by_source = (defaultdict(Counter) for _ in range(4))
    intervals = defaultdict(list)
    extract = defaultdict(list)
    wire_hashes = defaultdict(set)
    hit_hashes = defaultdict(list)
    scores = {tuple(r[:3]): (r[3], r[4], r[5]) for r in d["scores"]}
    settled = set()
    event_cost = {}
    jobs = []
    for j in d["jobs"]:
        src, phase, hid, qid = (j[k] for k in ("source", "kind", "history", "query"))
        if j["status"] not in {"succeeded", "failed", "blocked", "cancelled"}:
            raise ValueError("Unfinished job: " + j["directory"])
        key = (src, phase, hid, qid)
        p = (root/j["directory"]).resolve()
        jobs.append({**j, "absolute_directory": str(p)})
        if j["status"] == "succeeded" and (phase == "history_build" or
                all(scores[(src,qid,k)][0]=="succeeded" for k in CUTOFFS)):
            settled.add(key)
        data = by_job[key]
        if j["started_at"] and j["ended_at"]:
            interval = tuple(datetime.fromisoformat(j[k]) for k in ("started_at","ended_at"))
            intervals[src].append(interval)
            data["job_seconds"] += (interval[1] - interval[0]).total_seconds()
        data["written"] += j["events"].get("written",0)
        starts,spans=written_intervals(p,src,hid,event_cost) if phase=="history_build" else ([],[])
        for row in records(p/"cache-events.jsonl"):
            if starts:
                when=datetime.fromisoformat(row["timestamp"])
                index=bisect_right(starts,when)-1
                if index>=0 and when<=spans[index][1]:
                    usage(row,spans[index][2])
            usage(row, by_stage[(src, row["stage"])])
            usage(row, data)
        for row in records(p/"api_audit.jsonl"):
            if row.get("event") != "model_call_attempt":
                continue
            stage = row["stage"]
            timings = by_stage[(src, stage)]
            if isinstance(row.get("elapsed_ms"), (float,int)):
                timings["call_seconds"] += row["elapsed_ms"]/1000
                timings["timed_attempts"] += 1
            if stage != "embedding" and row.get("status") == "success" and row.get("input_sha256") and row.get("output_sha256"):
                digest = (row["input_sha256"],row["output_sha256"])
                wire_hashes[(src,stage)].add(digest)
                if row.get("cache_status") == "hit":
                    hit_hashes[(src,stage)].append(digest)
                    u = row.get("usage") or {}
                    for target in (timings,data):
                        if isinstance(u.get("total_tokens"),int):
                            target["replay_tokens"] += u["total_tokens"]
                            target["replays_with_usage"] += 1
            if stage == "extract" and row.get("status") == "success" and row.get("seed_key"):
                extract[(src,hid,row["seed_key"])].append(tuple(row.get(k) for k in
                    ("input_sha256","system_context_sha256","user_input_sha256","output_sha256","cache_status")))
    for key, c in by_job.items():
        by_phase[key[:2]].update(c)
        by_source[key[0]].update(c)
    for src in NAMES:
        by_source[src]["active_seconds"] = interval_union(intervals[src])
        for k in ("upstream","hits","lookups","total_tokens","prompt_tokens","completion_tokens","unknown_usage"):
            field = "llm_"+k if k in {"upstream","hits","lookups"} else k
            assert by_source[src][field] == d["datasets"][src][k], (root.name,src,k)
        for k in ("lookups","hits"):
            assert by_source[src]["vec_"+k] == d["datasets"][src]["vector_"+k]
    return dict(root=root, raw=d, by_source=by_source, by_phase=by_phase, by_stage=by_stage, by_job=by_job,
                total=sum(by_source.values(),Counter()), event_cost=event_cost, scored=scores, settled=settled, extract=extract, jobs=jobs, wire_hashes=wire_hashes, hit_hashes=hit_hashes,
                started=started.isoformat(), finished=finished.astimezone(started.tzinfo).isoformat(),
                wall_seconds=(finished-started).total_seconds())


def pair(cold, warm):
    row = {}
    for k in ("llm_upstream","vec_upstream","total_tokens","prompt_tokens","completion_tokens","unknown_usage",
              "job_seconds","active_seconds","call_seconds","timed_attempts","written","http_429","replay_tokens","replays_with_usage"):
        row[k] = savings(cold[k], warm[k])
    for pre in ("llm","vec"):
        rates = []
        for c in (cold,warm):
            h,n = c[pre+"_hits"],c[pre+"_lookups"]
            rates.append(dict(hits=h,lookups=n,percent=percent(h,n)))
        a,b = (v["percent"] for v in rates)
        row[pre+"_cache"] = dict(baseline=rates[0],warm=rates[1],pp=b-a if a is not None and b is not None else None)
    return row


def attempt_costs(run):
    costs = []
    for name in run["raw"]["attempts"]:
        path=run["root"].parent/name
        report=read(path/"daily-metrics.json")
        ds=report["datasets"].values()
        llm=Counter()
        for c in ds:
            for k in ("upstream","total_tokens","hits","lookups","unknown_usage","vector_hits","vector_lookups"):
                llm[k]+=c[k]
        start=datetime.fromisoformat(re.search(r"开始时间\s+(\S+)",(path/"run-status.md").read_text())[1])
        stop=datetime.fromisoformat(read(path/"runtime/canonical-launcher.json")["finished_at"]).astimezone(start.tzinfo)
        costs.append(dict(name=name,start=start.isoformat(),stop=stop.isoformat(),
                          seconds=(stop-start).total_seconds(),scores=report["status_counts"],**llm))
    return costs


def first_prompt_dates(run):
    root = run["root"]
    path = root.parent.parent/"env/sut/jiuwen_memory/construction/extractor_impl/llm_extractor.py"
    names = {"_OBSERVATION_DATE_PREFIX", "_SOURCE_PREFIX"}
    templates = {n.targets[0].id: ast.literal_eval(n.value) for n in ast.parse(path.read_bytes()).body
                 if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name) and n.targets[0].id in names}
    events = {}
    out = []
    for f in root.glob("artifacts/canonical/histories/*.json"):
        h = read(f)["history"]
        events[h["history_id"]] = h["events"][0]
    for j in run["jobs"]:
        if j["kind"] != "history_build":
            continue
        event = events[j["history"]]
        audit = Path(j["absolute_directory"])/"api_audit.jsonl"
        row = next((x for x in records(audit) if x.get("stage")=="extract" and x.get("status")=="success"
                    and x.get("seed_key")==event["event_id"]), None)
        if row is None:
            continue
        stamp = datetime.fromisoformat(row["timestamp"]).astimezone(timezone.utc).date().isoformat()
        dates = {stamp,str(event.get("timestamp") or "")[:10],
                 *(str(v)[:10] for v in (event.get("metadata") or {}).values())}
        # Historical helper for pre-Phase-45 UUID-normalized warm-cache audits.
        block = templates["_SOURCE_PREFIX"].format(unit_id="__MEM2_SOURCE_000001__", unit_content=event["content"])
        match = None
        for date in sorted(dates):
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",date):
                continue
            msg = templates["_OBSERVATION_DATE_PREFIX"].format(date=date)+block
            encoded = json.dumps([dict(role="user",content=msg)], ensure_ascii=False,
                                 separators=(",",":"), sort_keys=True).encode()
            if hashlib.sha256(encoded).hexdigest()==row["user_input_sha256"]:
                match=date
                break
        out.append(dict(run=j["run"],source=j["source"],seed=event["event_id"],
                        matched_date=match,audited_user_hash=row["user_input_sha256"]))
    return out


def display_text(value):
    return re.sub(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)", "•••-••-••••", value)


def answers_for_round(run):
    chosen = {(src, q, k): (status, metric, score, name)
              for src, q, k, status, metric, score, name in run["raw"]["scores"]}
    answers = {}
    for name in run["raw"]["attempts"]:
        for path in (run["root"].parent/name).glob("artifacts/canonical/query-results/*.json"):
            for k, row in read(path)["cutoffs"].items():
                ev = row["evaluation"]
                key = (ev["source_id"], ev["query_id"], int(k))
                status, metric, score, attempt = chosen[key]
                if attempt != name or status != "succeeded":
                    continue
                judge = row["judge"]
                if (ev["status"], judge["primary_metric_name"], judge["primary_metric_value"]) != (status, metric, score):
                    raise ValueError(f"Native score differs at {key}")
                answers[key] = dict(status=status, metric=metric, score=score, passed=judge["passed"],
                                    answer=display_text(row["answer"]["answer"]),
                                    rationale=display_text(judge["rationale"]), attempt=name)
    for key, (status, metric, score, attempt) in chosen.items():
        if status == "succeeded" and key not in answers:
            raise ValueError(f"Missing selected answer at {key}")
        if key not in answers:
            answers[key] = dict(status=status, metric=metric, score=score, passed=None,
                                answer=None, rationale=None, attempt=attempt)
    return answers


def question_details(cold, warm):
    first, hot = answers_for_round(cold), answers_for_round(warm)
    questions = []
    for path in cold["root"].glob("artifacts/canonical/queries/*.json"):
        payload = read(path)
        src, query = payload["source_id"], payload["query"]
        qid, spec = query["query_id"], query["evaluation"]
        cutoffs = [dict(depth=k, baseline=first[(src,qid,k)], warm=hot[(src,qid,k)]) for k in CUTOFFS]
        questions.append(dict(source=src, query=qid, title=QUESTION_TITLES.get(qid,qid),
                              question=display_text(query["question"]),
                              references=[display_text(v) for v in spec["reference_answers"]],
                              options=[display_text(v) for v in spec["answer_options"]],
                              correct_option=spec["metadata"].get("correct_option_letter"),
                              rubric=[display_text(v) for v in spec["rubric_items"]], cutoffs=cutoffs))
    return sorted(questions, key=lambda q:(q["source"],q["query"]))


def compare(cold, warm):
    p,w = cold["root"],warm["root"]
    m = read(p/"mini8-selection-manifest.json")
    assert m == read(w/"mini8-selection-manifest.json")
    assert read(p/"cache-deployment.json") == read(w/"cache-deployment.json")
    assert (p/"mini8-memory.json").read_bytes()==(w/"mini8-memory.json").read_bytes()
    assert cold["raw"]["run"]["run_id"]!=warm["raw"]["run"]["run_id"]
    for g in ("histories","queries"):
        a,b = [t/"artifacts/canonical"/g for t in (p,w)]
        assert {f.name for f in a.glob("*.json")}=={f.name for f in b.glob("*.json")}
        for f in a.glob("*.json"):
            x,y=read(f),read(b/f.name)
            if g=="histories":
                assert x["runtime_scope"].pop("org")!=y["runtime_scope"].pop("org")
            assert x==y
    expected = {(src,q,k) for src,spec in m["sources"].items() for q in spec["query_ids"] for k in CUTOFFS}
    assert set(cold["scored"])==set(warm["scored"])==expected
    common_events=cold["event_cost"].keys() & warm["event_cost"].keys()
    matched_events={}
    for src in NAMES:
        keys=[k for k in common_events if k[0]==src]
        matched_events[src]=pair(*(sum((r["event_cost"][k] for k in keys),Counter()) for r in (cold,warm)))
    matched_events_total=pair(*(sum((r["event_cost"][k] for k in sorted(common_events)),Counter()) for r in (cold,warm)))
    eligible = cold["settled"] & warm["settled"]
    work = []
    for run in (cold,warm):
        work.append(sum((run["by_job"][key] for key in eligible), Counter()))
    paired = []
    averages = []
    for src in NAMES:
        for k in CUTOFFS:
            entries = []
            for q in m["sources"][src]["query_ids"]:
                key = (src,q,k)
                a,b = [r["scored"][key] for r in (cold,warm)]
                both = a[0]==b[0]=="succeeded" and a[2] is not None and b[2] is not None
                if both and a[1]!=b[1]:
                    raise ValueError("Different native metrics")
                entry = dict(source=src,query=q,depth=k,metric=a[1] or b[1],baseline_status=a[0],warm_status=b[0],
                             baseline=a[2],warm=b[2],delta=b[2]-a[2] if both else None)
                paired.append(entry)
                entries.append(entry)
            same = [e for e in entries if e["delta"] is not None]
            averages.append(dict(source=src,depth=k,metric=next((e["metric"] for e in entries if e["metric"]),None),
                            baseline_n=sum(e["baseline_status"]=="succeeded" for e in entries),
                            warm_n=sum(e["warm_status"]=="succeeded" for e in entries), paired_n=len(same),
                            baseline=statistics.mean(e["baseline"] for e in same) if same else None,
                            warm=statistics.mean(e["warm"] for e in same) if same else None,
                            delta=statistics.mean(e["delta"] for e in same) if same else None))
    stability = defaultdict(Counter)
    for (src,h,seed), calls in warm["extract"].items():
        prev = cold["extract"].get((src,h,seed))
        if not prev:
            continue
        for ix,sys,user,out,cache in calls:
            c=stability[src]
            c["paired_warm_attempts"]+=1
            c["same_system"] += int(any(row[1]==sys for row in prev))
            c["same_user"] += int(any(row[2]==user for row in prev))
            same = [row for row in prev if row[0]==ix and ix]
            c["same_input"] += int(bool(same))
            c["cache_hits"] += int(cache=="hit")
            c["same_input_hit"] += int(bool(same) and cache=="hit")
            c["same_input_hit_same_output"] += int(cache=="hit" and any(row[3]==out for row in same))
    score_changes = Counter()
    for row in paired:
        if row["delta"] is not None:
            delta=row["delta"]
            score_changes["equal" if delta==0 else "higher" if delta>0 else "lower"]+=1
        elif row["warm_status"]=="succeeded":
            score_changes["warm_only"]+=1
        elif row["baseline_status"]=="succeeded":
            score_changes["baseline_only"]+=1
        else:
            score_changes["neither"]+=1
    stage_totals={k:pair(*(sum((r["by_stage"][(s,k)] for s in NAMES),Counter()) for r in (cold,warm))) for k in STAGES}
    verified_hits = {s:{k:sum(digest in cold["wire_hashes"][(s,k)] for digest in warm["hit_hashes"][(s,k)])
                         for k in STAGES if k!="embedding"} for s in NAMES}
    incident=list(records(w/"warm-transport-recovery.jsonl"))
    attempts=[attempt_costs(cold),attempt_costs(warm)]
    start = read(w/"warm-start.json")
    totals=pair(cold["total"],warm["total"])
    totals["wall_seconds"]=savings(cold["wall_seconds"],warm["wall_seconds"])
    runs = [{k:r[k] for k in ("started","finished","wall_seconds","jobs")} |
            {k:r["raw"][k] for k in ("attempts","status_counts","errors","wire_audit")} for r in (cold,warm)]
    return dict(selection_digest=m["selection_digest"],warm_start=start,baseline_path=str(p),warm_path=str(w),
                runs=runs,attempt_costs=attempts,incident=incident,totals=totals,matched_events=matched_events,matched_events_total=matched_events_total,matched_jobs=pair(*work),matched_job_ids=sorted(eligible),
                sources={s:pair(cold["by_source"][s],warm["by_source"][s]) for s in NAMES},
                phases={s:{k:pair(cold["by_phase"][(s,k)],warm["by_phase"][(s,k)]) for k in PHASES} for s in NAMES},
                stages={s:{k:pair(cold["by_stage"][(s,k)],warm["by_stage"][(s,k)]) for k in STAGES} for s in NAMES},
                all_sources_by_stage=stage_totals, score_changes=dict(score_changes),
                verified_cross_round_hits=verified_hits, stability=stability, first_prompt_dates=first_prompt_dates(cold)+first_prompt_dates(warm),
                score_by_cutoff=averages, scores=paired, questions=question_details(cold,warm))


def fmt(v, decimals=0):
    return "—" if v is None else f"{v:,.{decimals}f}"


def change(metric):
    n=metric["saved"]
    if n==0:
        return "持平"
    return ("省 " if n>0 else "增 ")+fmt(abs(metric["saved_percent"]),1)+"%" if metric["baseline"] else "新增"


def transition(metric, decimals=0):
    return f'{fmt(metric["baseline"],decimals)} → {fmt(metric["warm"],decimals)}'


def cache_display(c):
    def side(x):
        return "—" if x["percent"] is None else f'{x["percent"]:.1f}% ({x["hits"]:,}/{x["lookups"]:,})'
    return side(c["baseline"])+" → "+side(c["warm"])


def html_table(headers, rows):
    def cells(row, tag):
        return "".join(f"<{tag}>{escape(str(v))}</{tag}>" for v in row)
    return ('<div class="scroll"><table><thead><tr>'+cells(headers,"th")+
            '</tr></thead><tbody>'+''.join('<tr>'+cells(row,"td")+'</tr>' for row in rows)+'</tbody></table></div>')


def minutes(metric):
    return transition({k:v/60 for k,v in metric.items() if k in {"baseline","warm"}},1)


def verdict(answer):
    if answer["status"] != "succeeded":
        return "未评"
    if answer["passed"] is None:
        return f'{answer["score"]:g} 分'
    return "对" if answer["passed"] else "错"


def render_questions(questions):
    counts = {}
    for run in ("baseline","warm"):
        results = [cut[run]["passed"] for q in questions for cut in q["cutoffs"]
                   if cut[run]["status"] == "succeeded" and cut[run]["passed"] is not None]
        counts[run] = f"{sum(results)}/{len(results)}"
    out = ['<section id="question-answers"><h2>8 道题的回答正确情况</h2>',
           f'<p>每格按「首轮 → 热轮」排列。6 道有对错判定的题按五个检索深度分别计数，首轮答对 {counts["baseline"]} 个已评分档位，热轮答对 {counts["warm"]} 个。另 2 道 BEAM 题展示各评分要点的平均分，满分 1 分。「未评」表示该档位没有有效评分。</p>']
    out.append(html_table(["评测集","题目",*(f"Top-{k}" for k in CUTOFFS)],
                          [[NAMES[q["source"]],q["title"],*[
                              verdict(cut["baseline"])+" → "+verdict(cut["warm"]) for cut in q["cutoffs"]]]
                           for q in questions]))
    out.append('<p>展开题目可查看原题、参考答案、两轮实际送评的回答和裁判记录。选择题展示送评的选项字母，原题及选项中的社保号码已遮盖。</p>')
    for q in questions:
        out.append(f'<details class="question"><summary>{escape(NAMES[q["source"]])} · {escape(q["title"])}</summary>'
                   f'<p><small>{escape(q["query"])}</small></p><p lang="en">{escape(q["question"])}</p>')
        out.append('<p><strong>参考答案</strong></p><ul>'+''.join(f'<li>{escape(v)}</li>' for v in q["references"])+'</ul>')
        if q["options"]:
            out.append('<p>参考选项 <strong>'+escape(q["correct_option"])+'</strong></p><ol type="A">'+
                       ''.join(f'<li>{escape(v)}</li>' for v in q["options"])+'</ol>')
        if q["rubric"]:
            out.append('<p><strong>评分要点</strong></p><ol>'+''.join(f'<li>{escape(v)}</li>' for v in q["rubric"])+'</ol>')
        out.append('<div class="scroll"><table class="answers"><thead><tr><th>检索深度</th><th>首轮回答</th><th>热轮回答</th></tr></thead><tbody>')
        for cut in q["cutoffs"]:
            out.append(f'<tr><th scope="row">Top-{cut["depth"]}</th>')
            for run in ("baseline","warm"):
                ans = cut[run]
                out.append('<td><strong>'+escape(verdict(ans))+'</strong>')
                if ans["answer"] is not None:
                    out.append('<div class="answer-text" lang="en">'+escape(ans["answer"])+'</div>')
                    if ans["rationale"]:
                        out.append('<details><summary>裁判记录</summary><div class="answer-text" lang="en">'+
                                   escape(ans["rationale"])+'</div></details>')
                else:
                    out.append('<div>运行状态 <code>'+escape(ans["status"])+'</code></div>')
                out.append('</td>')
            out.append('</tr>')
        out.append('</tbody></table></div></details>')
    out.append('</section>')
    return '\n'.join(out)


def render(d):
    t=d["totals"]
    first_run,hot_run=d["runs"]
    warm=Path(d["warm_path"])
    prior=Path(d["baseline_path"])
    out=['''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>8 题热缓存复测</title><style>
    body{font:15px/1.65 system-ui,"PingFang SC",sans-serif;color:#182c32;background:#f7f8f4;margin:0}
    main{max-width:1280px;margin:auto;padding:36px clamp(16px,4vw,64px) 64px}h1{font-size:clamp(30px,4vw,48px);margin:.3em 0}
    h2{font-size:24px;margin:36px 0 6px}p{max-width:96ch;margin:.5em 0 1em}.over{color:#315f5c;font-weight:650}
    .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin:22px 0}.card,.scroll{background:white;border:1px solid #cdd8d5;border-radius:10px}
    .card{padding:14px 18px}.card b,.card small{display:block}.card b{color:#124d49;font-size:24px}.scroll{overflow:auto;margin:12px 0}
    table{min-width:100%;border-collapse:collapse;font-size:14px;font-variant-numeric:tabular-nums}tr:nth-child(even){background:#f4f7f5}
    th,td{white-space:nowrap;padding:8px 12px;text-align:left;border-bottom:1px solid #dee6e2}th{background:#e1ebe6}
    a{color:#105950}details{margin:14px 0}summary{cursor:pointer;font-weight:650}code{overflow-wrap:anywhere}footer{margin-top:28px}
    .question{padding:8px 12px;border-bottom:1px solid #cdd8d5}.answers{table-layout:fixed;width:100%;min-width:520px}.answers th:first-child{width:5em}
    .answers td{vertical-align:top;white-space:normal;overflow-wrap:anywhere}.answer-text{white-space:pre-wrap}.answers details{margin:5px 0}
    @media print{body{background:white}main{padding:0}.scroll{overflow:visible}table{font-size:9px}th,td{white-space:normal;padding:3px}}
    </style></head><body><main><div class="over">Agent Memory · 本地 Daily 评测</div><h1>8 题热缓存复测</h1>''']
    out.append(f'<p>四个评测集各 2 题，检索深度为 10、20、50、100、200。首轮有效评分 {first_run["status_counts"].get("succeeded",0)}/40，热轮 {hot_run["status_counts"].get("succeeded",0)}/40。5 段历史使用新的后端命名空间，从原始事件重新写入。启动时共用的 SQLite 中已有 {d["warm_start"]["sqlite"]["llm-responses.sqlite3"]["rows"]:,} 条完整 LLM 响应、{d["warm_start"]["sqlite"]["embedding-vectors.sqlite3"]["rows"]:,} 条向量。</p>')
    out.append('<div class="grid">')
    for label,key in (("LLM 实发请求","llm_upstream"),("上游已报告 token","total_tokens"),("整轮墙钟（分钟）","wall_seconds"),("本地向量实发批次","vec_upstream")):
        v=t[key]
        disp=minutes(v) if key=="wall_seconds" else transition(v)
        out.append(f'<div class="card">{label}<b>{change(v)}</b><small>{disp}</small></div>')
    out.append('</div><p>以下成对数值均按「首轮 → 热轮」排列。LLM 实发含重试，仅累计上游返回的 token。缓存回放的原始 usage 和本地向量 token 单列于各自的记录。首轮和热轮实发未返回完整 usage 的次数为 '+transition(t["unknown_usage"])+'。整轮墙钟包含并行、排队与续跑间隔。</p>')
    refs=sum(sum(row.values()) for row in d["verified_cross_round_hits"].values())
    out.append(f'<p>热轮有 {t["llm_cache"]["warm"]["hits"]:,} 次 LLM 查库命中，其中 {refs:,} 次可与首轮同阶段的完整请求和回复正文哈希直接配对。热轮 {t["replays_with_usage"]["warm"]:,} 条回放记录原始用量合计 {t["replay_tokens"]["warm"]:,} token，本次无需实发。这是已命中响应的原始用量。两轮实发差额另见上表。命中率也包含同轮内重复请求。</p>')
    out.append(render_questions(d["questions"]))
    # Shared columns keep distinctions between transport attempts, local vectors, and elapsed clocks visible.
    def common(row):
        return [cache_display(row["llm_cache"]),cache_display(row["vec_cache"]),transition(row["llm_upstream"]),
                transition(row["total_tokens"]), change(row["total_tokens"])]
    head=["LLM 命中率（命中/查库）","向量命中率（文本）","LLM 实发","已报 token","token 变化"]
    if d.get("incident"):
        log=d["incident"]
        waiting=next((v for v in log if v["phase"]=="waiting_for_provider"),None)
        ready=next((v for v in log if v["phase"]=="provider_ready"),None)
        measured=(datetime.fromisoformat(ready["time"])-datetime.fromisoformat(waiting["time"])).total_seconds()/60 if waiting and ready else None
        checks=[v for v in log if v["phase"] in {"provider_ready","provider_unavailable"}]
        usage=sum((v.get("probe_usage") or {}).get("total_tokens",0) or 0 for v in checks)
        message=f'恢复进程启动后，用于确认端点可用的时间为 {fmt(measured,1)} 分钟。' if measured is not None else '热轮出现供应商连接中断。'
        out.append('<h2>端点中断与续跑用量</h2><p>'+message+f'模型健康检查单列，已报告 {usage:,} token。每次尝试的实发和重复历史写入均计入所属轮。下表按各自尝试显示评分覆盖，轮次汇总按题目及检索深度去重。</p>')
        rows=[]
        for label,attempts in zip(("首轮","热轮"),d["attempt_costs"]):
            for attempt in attempts:
                rows.append([label,attempt["name"],fmt(attempt["seconds"]/60,1),fmt(attempt["upstream"]),fmt(attempt["total_tokens"]),
                             f'{attempt["hits"]:,}/{attempt["lookups"]:,}',f'{attempt["vector_hits"]:,}/{attempt["vector_lookups"]:,}',str(attempt["scores"])])
        out.append(html_table(["轮次","尝试","墙钟分钟","LLM 实发","已报 token","LLM 命中/查库","向量命中/查库","本次评分"],rows))
    aligned=d["matched_events_total"]
    out.append(f'<p><strong>在两轮共同写完的 {aligned["written"]["warm"]:,} 条历史事件上</strong>，按每条事件的首次成功写入配对，已报 token {change(aligned["total_tokens"])}（{transition(aligned["total_tokens"])}），LLM 实发请求{change(aligned["llm_upstream"])}（{transition(aligned["llm_upstream"])}）。相同事件的累计处理时长{change(aligned["job_seconds"])}。</p>')
    out.append('<h2>各评测集的实际用量和时间</h2>')
    out.append(html_table(["评测集",*head,"向量实发批次","活动分钟"],[[name,*common(d["sources"][s]),transition(d["sources"][s]["vec_upstream"]),minutes(d["sources"][s]["active_seconds"])] for s,name in NAMES.items()]))
    out.append('<p>活动分钟取同一数据集所有已启动任务时间区间的并集。并行任务的重叠时间只计一次，两次尝试间的空档排除。四个数据集可同时运行。</p>')
    out.append('<h2>历史写入与检索评分</h2>')
    out.append(html_table(["评测集","阶段",*head,"写入事件（含重试）","任务累计分钟"],
                [[name,pname,*common(c),transition(c["written"]),minutes(c["job_seconds"])] for s,name in NAMES.items()
                 for phase,pname in PHASES.items() for c in [d["phases"][s][phase]]]))
    out.append('<p>任务累计时长从调度器领取任务计至终态。多 worker 的时长会相加。历史写入产生记忆库，原生质量分在检索评分阶段生成。</p>')
    out.append('<h2>逐阶段请求、token 与调用耗时</h2><p>调用秒数累计模型审计的每一次尝试，含本地命中、限流等待和重试。向量行使用本地服务的实发批数及文本命中率，计费 LLM 请求和 token 均为零。无查库显示为 —。</p>')
    across=d["all_sources_by_stage"]
    out.append(html_table(["全部评测集","命中率 首 → 热","LLM 实发 首 → 热","净省请求","上游 token 首 → 热","净省 token","累计调用分钟 首 → 热"],
        [[n,cache_display(c["vec_cache"] if k=="embedding" else c["llm_cache"]),transition(c["llm_upstream"]),
          fmt(c["llm_upstream"]["saved"]),transition(c["total_tokens"]),fmt(c["total_tokens"]["saved"]),minutes(c["call_seconds"])]
         for k,n in STAGES.items() for c in [across[k]]]))
    for src,name in NAMES.items():
        out.append(f'<details open><summary>{name}</summary>')
        rows=[]
        for stage,name2 in STAGES.items():
            c=d["stages"][src][stage]
            rows.append([name2,cache_display(c["vec_cache"] if stage=="embedding" else c["llm_cache"]),
                         transition(c["llm_upstream"]),transition(c["vec_upstream"]),transition(c["prompt_tokens"]),
                         transition(c["completion_tokens"]),transition(c["total_tokens"]),transition(c["call_seconds"],1)])
        out.append(html_table(["阶段","SQLite 命中率","LLM 实发","向量实发批次","输入 token","输出 token","总 token","累计调用秒数"],rows))
        out.append('</details>')
    m=d["matched_jobs"]
    hf=sum(k[1]=="history_build" for k in d["matched_job_ids"])
    qf=sum(k[1]=="query_eval" for k in d["matched_job_ids"])
    out.append('<h2>两轮共同完成的工作</h2>')
    out.append(f'<p>两轮都完成的 {hf} 段历史与 {qf} 个五档齐全的题目纳入下表。每个入选任务在对应轮内的所有尝试都计入。上方整轮数字还包含阻塞前的已执行工作，以及仅一轮完成的任务。</p>')
    out.append(html_table(["范围",*head,"任务累计分钟"],[["共同完成任务",*common(m),minutes(m["job_seconds"])]]))
    out.append('<h2>相同历史事件的首次写入</h2><p>按历史与事件 ID 取两轮都实际写完的事件。每轮仅取该事件第一次成功写入，累计其开始至写完之间的传输用量与事件时长。此口径可衡量相同历史内容的复测成本，剔除跨尝试重复写入、单轮独有事件和中断前未写完的事件。</p>')
    matched=d["matched_events"]
    out.append(html_table(["评测集","可配对事件",*head,"事件累计分钟"],[
        [name,fmt(matched[src]["written"]["baseline"]),*common(matched[src]),minutes(matched[src]["job_seconds"])] for src,name in NAMES.items()]+[["合计",fmt(aligned["written"]["warm"]),*common(aligned),minutes(aligned["job_seconds"])]]))
    out.append('<p>首轮在供应商限流后选择性续跑，热轮从开始就启用跨 worker 的 45 请求/分钟限流。两轮实际节省额同时受限流、完成范围、检索候选及输出变化影响。</p>')
    out.append('<h2>抽取请求为何命中或未命中</h2><p>按数据集、历史和源事件匹配抽取请求，表中计数单位是可在首轮找到同事件成功请求的热轮成功调用。完整输入包含提示词和请求参数。回放一致核对助手正文哈希。</p>')
    out.append(html_table(["评测集","可配对调用","系统消息一致","用户消息一致","完整输入一致","相同输入且命中","命中且回复一致"],
                          [[n,*[d["stability"].get(s,{}).get(k,0) for k in ("paired_warm_attempts","same_system","same_user","same_input","same_input_hit","same_input_hit_same_output")]] for s,n in NAMES.items()]))
    if d.get("first_prompt_dates"):
        out.append('<p>用原始首事件正文、固定源 ID 占位符与抽取模板重建首条用户消息，逐一与真实请求的 SHA-256 对照。下表的日期均通过哈希核对。日期不同会改变这条请求。后续请求还可包含已有记忆与对话上下文。</p>')
        raw=d["first_prompt_dates"]
        seeds=sorted({(r["source"],r["seed"]) for r in raw})
        out.append(html_table(["评测集","首事件","首轮提示词日期","热轮提示词日期"],[[NAMES[src],seed,*[
            "、".join(sorted({r["matched_date"] for r in raw if r["source"]==src and r["seed"]==seed and r["run"] in run["attempts"] and r["matched_date"]})) or "—" for run in (first_run,hot_run)]] for src,seed in seeds]))
    out.append('<h2>各检索深度的原生评分</h2><p>均分仅比较两轮均有有效分数的相同题目。分差为热轮减首轮，缺失或阻塞的评分保留其状态。</p>')
    quality=Counter(d["score_changes"])
    out.append(f'<p>两轮评分相同 {quality["equal"]} 个档位，热轮提高 {quality["higher"]} 个、降低 {quality["lower"]} 个。仅热轮有效 {quality["warm_only"]} 个，仅首轮有效 {quality["baseline_only"]} 个，两轮均缺失 {quality["neither"]} 个。</p>')
    out.append(html_table(["评测集","Top-K","原生指标","有效题数 首 → 热","配对题数","首轮均分","热轮均分","分差"],[
        [NAMES[v["source"]],v["depth"],v["metric"] or "—",f'{v["baseline_n"]} → {v["warm_n"]}',v["paired_n"],fmt(v["baseline"],3),fmt(v["warm"],3),fmt(v["delta"],3)] for v in d["score_by_cutoff"]]))
    out.append('<details><summary>逐题逐档的 40 个评分位置</summary>'+html_table(["评测集","题目","Top-K","首轮状态","热轮状态","首轮分数","热轮分数","分差"],[
        [NAMES[v["source"]],v["query"],v["depth"],v["baseline_status"],v["warm_status"],fmt(v["baseline"],3),fmt(v["warm"],3),fmt(v["delta"],3)] for v in d["scores"]])+'</details>')
    out.append('<h2>运行记录与接续</h2>')
    out.append(html_table(["轮次","开始（北京时间）","结束（北京时间）","墙钟分钟","评分状态"],[
        [label,r["started"][:19].replace("T"," "),r["finished"][:19].replace("T"," "),fmt(r["wall_seconds"]/60,1),
         " · ".join(f"{k} {v}" for k,v in r["status_counts"].items())] for label,r in zip(("首轮（含续跑）","热缓存复测"),(first_run,hot_run))]))
    problems=[[label,NAMES.get(row[1],row[1]),row[2],row[3],row[4]] for label,r in zip(("首轮","热轮"),(first_run,hot_run)) for row in r["errors"]]
    if problems:
        out.append('<details><summary>失败与跳过记录</summary>'+html_table(["轮次","评测集","对象","类别","原因"],problems)+'</details>')
    links=[("首轮完整日报",report_file(prior).with_name("campaign-report.html" if (prior/"campaign-metrics.json").exists() else "daily-report.html")),
           ("热轮完整日报",report_file(warm).with_name("campaign-report.html" if (warm/"campaign-metrics.json").exists() else "daily-report.html")),
           ("比较数据 JSON",warm/"warm-cache-comparison.json"),("热轮开始时的缓存",warm/"warm-start.json"),
           ("分钟级接续记录",warm/"warm-progress.jsonl"),("固定样本清单",warm/"mini8-selection-manifest.json")]
    if d.get("incident"):
        links.append(("供应商恢复与探针记录",warm/"warm-transport-recovery.jsonl"))
        for attempt_name in hot_run["attempts"][1:]:
            checkpoints=warm.parent/attempt_name/"warm-progress.jsonl"
            if checkpoints.is_file():
                links.append(("续跑分钟级接续记录",checkpoints))
    out.append('<footer>'+' · '.join('<a href="'+escape(os.path.relpath(path,warm))+'">'+label+'</a>' for label,path in links)+'</footer></main></body></html>')
    return "\n".join(out)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline",type=Path)
    parser.add_argument("warm",type=Path)
    args=parser.parse_args()
    warm=args.warm.resolve()
    data=compare(analyze(args.baseline.resolve()),analyze(warm))
    save(warm/"warm-cache-comparison.json",json.dumps(data,ensure_ascii=False,indent=2)+"\n")
    save(warm/"warm-cache-comparison.html",render(data))
    print(warm/"warm-cache-comparison.html")
