"""Reconcile a native one-cutoff run with the earlier five-cutoff receipts."""
from collections import Counter, defaultdict
from datetime import datetime
from itertools import chain
from html import escape
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from daily_metrics import distribution, lines, read, save

ROOT = Path("/Volumes/data1/agent-memory-daily-bench/reports")
RUN = ROOT / "2026-11-27-phase7-infer-false-top50-direct"
PROBE = ROOT / "2026-11-27-phase7-infer-false-top50"
OLD = ROOT / "2026-11-27-v41-mini8-warm-transport"
COMP = ROOT / "2026-11-27-mini8-competitors"
DATASETS = {"beam":"BEAM","locomo_refined":"LoCoMo Refined","longmemeval":"LongMemEval","personamem":"PersonaMem"}
PHASE = {"history":"灌历史","retrieval":"检索 / 查询改写","answer":"作答","judge":"判分","embed_history":"历史向量","embed_query":"查询向量"}
LLM = ("history","retrieval","answer","judge")


def counter():
    return Counter(dict.fromkeys(["attempts","upstream","input","output","tokens","missing_usage","lookups","hits","errors"],0))


def add(c, r):
    c["attempts"] += 1
    c["upstream"] += r["upstream"]
    c["lookups"] += r["lookups"]
    c["hits"] += r["hits"]
    c["errors"] += int(r["status"] != 200)
    if r["upstream"]:
        u = r.get("usage", {})
        c["missing_usage"] += int("total_tokens" not in u)
        for k,f in (("input","prompt_tokens"),("output","completion_tokens"),("tokens","total_tokens")):
            c[k] += u.get(f,0)


def scan(path, *, previous=False):
    stages = {s:{p:counter() for p in PHASE} for s in DATASETS}
    durations = {s:Counter() for s in DATASETS}
    seen = defaultdict(list)
    history = []
    config_audit = Counter()
    new = path == RUN
    by_hist = {v["history"]["history_id"]:v for v in (read(p) for p in (path/"artifacts/canonical/histories").glob("*.json"))}
    for jobfile in sorted((path/"runtime/jobs").glob("*.json")):
        j = read(jobfile)["job"]
        job = path / "canonical-worker" / j["kind"] / j["job_id"]
        history_job = j["kind"] == "history_build"
        receipts = [job]
        recovery_job = path / "qa-recovery" / j["job_id"]
        if new and not history_job and recovery_job.is_dir():
            receipts.append(recovery_job)
        hid = j["history_id"]
        src = by_hist[hid]["source_id"]
        windows = None
        if previous and not history_job:
            windows = [(job/f"cutoff-{k}.json").stat().st_mtime for k in (20,50)]
        selected_answers = 0
        for r in chain.from_iterable(lines(folder/"cache-events.jsonl") for folder in receipts):
            stage = r["stage"]
            if stage == "embedding":
                phase = "embed_history" if history_job else "embed_query"
            elif history_job:
                phase = "history"
            elif stage in ("answer","judge"):
                phase = stage
                if windows:
                    stamp = datetime.fromisoformat(r["timestamp"]).timestamp()
                    if not windows[0] < stamp <= windows[1]:
                        continue
                selected_answers += int(stage=="answer")
            else:
                assert stage == "query_rewrite", stage
                phase = "retrieval"
            add(stages[src][phase],r)
            if phase in LLM and isinstance(r.get("prompt_length"),int):
                seen[src].append(r["prompt_length"])
        if windows:
            assert selected_answers == 1, j["query_id"]
        if new:
            for a in chain.from_iterable(lines(folder/"api_audit.jsonl") for folder in receipts):
                if a.get("event") != "model_call_attempt" or a.get("stage")=="embedding" or a.get("status")!="success":
                    continue
                config_audit["success"] += 1
                assert a["model"] == "DeepSeek-V4.1-Flash-1017" and a["max_tokens"] == 65536
                detail = a["usage"]["completion_tokens_details"]
                config_audit["reasoning_tokens"] += detail["reasoning_tokens"]
            if history_job:
                assert not (job/"history-llm-guard.jsonl").exists()
                writes = list(lines(job/"infer-writes.jsonl"))
                events = by_hist[hid]["history"]["events"]
                assert [r["event"] for r in writes] == [e["event_id"] for e in events]
                assert all(r["infer"] is False and r["classifier"]=="KeywordClassifier" and r["unit_count"]>=1 for r in writes)
                hist_files = (path/"artifacts/canonical/history-builds").glob("*.json")
                sealed = next(h for h in map(read,hist_files) if h["history_id"] == hid)
                assert sealed["seeded_event_count"] == len(writes) and sealed["manifest_sha256"]
                direct_count = sum(len(v) for v in sealed["key2ids"].values())
                assert direct_count == sum(r["unit_count"] for r in writes)
                wall_sec = read(job/"add_metrics.json")["wall_ms"]/1000
                durations[src]["history"] += wall_sec
                history.append({"source":src,"history":hid,"events":len(writes),"returned_units":direct_count,
                                "persisted_units":len(sealed["persisted_units"]),"write_seconds":wall_sec,"manifest":sealed["manifest_sha256"]})
    phase_totals = {}
    for phase in PHASE:
        agg = counter()
        for src in stages:
            agg.update(stages[src][phase])
        phase_totals[phase] = agg
    total = counter()
    for p in LLM:
        total.update(phase_totals[p])
    return {"llm":total,"stages":phase_totals,"by_dataset":stages,"history":history,"durations":durations,
            "prompt_lengths":{s:distribution(seen[s]) for s in DATASETS},"successful_llm_audit":config_audit}


def display(text):
    text = re.sub(r"<(mem_thinking|judge_thinking|think)>.*?</\1>", "", text or "", flags=re.S | re.I)
    return re.sub(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)", "•••-••-••••", text.strip())


def final_text(text):
    text = display(text)
    # Surface the protocol's explicit final-answer field where available.
    matches = list(re.finditer(r"(?im)^\s*(?:\*\*)?ANSWER\s*:(?:\*\*)?\s*",text))
    return text[matches[-1].end():].strip() if matches else text


def collect():
    new,old,probe = scan(RUN),scan(OLD,previous=True),scan(PROBE)
    meta = read(RUN/"run-spec.json")
    raw = read(RUN/"report.json")
    assert raw["query_count"] == raw["query_cutoff_count"] == 8
    assert new["stages"]["history"]["attempts"]==0 and len(new["history"])==5
    assert new["successful_llm_audit"]["reasoning_tokens"] == 0
    selection = read(COMP/"competition-metrics.json")
    questions = {q["query"]:q for q in selection["questions"]}
    rows = []
    native_results = sorted((RUN/"artifacts/canonical/query-results").glob("*.json"))
    recovered = sorted((RUN/"qa-recovery/artifacts/canonical/query-results").glob("*.json"))
    assert len(native_results) == raw["status_counts"]["succeeded"]
    for p in [*native_results,*recovered]:
        cuts=read(p)["cutoffs"]; assert set(cuts)=={"50"}
        r = cuts["50"];v = r["evaluation"];g = r["judge"];q=questions[v["query_id"]]
        assert v["top_k"]==50 and v["source_id"]==q["source"] and v["primary_metric_value"]==g["primary_metric_value"]
        metrics = v["metrics"];src = q["source"]
        for phase, f in (("retrieval","memory_retrieval_e2e_wall_ms"),("answer","answer_latency_ms"),("judge","judge_latency_ms")):
            new["durations"][src][phase] += metrics[f]/1000
        rows.append(dict(source=src,id=q["query"],title=q["title"],question=q["question"],references=q["references"],
            correct_option=q["correct_option"],rubric=q["rubric"],protocol=v["protocol_id"],actual_k=int(metrics["retrieved_context_count"]),
            old=q["results"]["Agent Memory"]["50"],resurface=q["results"]["Resurface"]["50"]["score"],
            mnemotree=q["results"]["mnemotree"]["50"]["score"],
            result_source="qa-recovery" if p in recovered else "canonical-worker",
            new={"status":"succeeded","score":g["primary_metric_value"],"passed":g["passed"],"answer":final_text(r["answer"]["answer"]),"rationale":display(g["rationale"])}))
    fulfilled = {r["id"] for r in rows}
    assert len(fulfilled)==len(rows)
    for jobfile in sorted((RUN/"runtime/jobs").glob("*.json")):
        job=read(jobfile)["job"]
        if job["kind"]!="query_eval" or job["query_id"] in fulfilled:continue
        root=RUN/"qa-recovery"/job["job_id"]
        err=read(root/"outcome.json")
        q=questions[job["query_id"]]
        rows.append(dict(source=q["source"],id=q["query"],title=q["title"],question=q["question"],references=q["references"],
            correct_option=q["correct_option"],rubric=q["rubric"],protocol="未完成评分",actual_k=None,old=q["results"]["Agent Memory"]["50"],
            resurface=q["results"]["Resurface"]["50"]["score"],mnemotree=q["results"]["mnemotree"]["50"]["score"],result_source="qa-recovery",
            new={"status":"failed","passed":None,"score":None,"answer":"未取得完整回答或判分","rationale":display(err["error"][:160])}))
    assert {r["id"] for r in rows}==set(questions)
    rows.sort(key=lambda r:(r["source"],r["id"]))
    for q in rows:
        if q["id"]=="conv-42#q0111" and q["new"]["passed"] is True and "at least 7" in q["new"]["answer"]:
            assert q["references"]==["Four"]
            q["review_note"]="参考答案为 4 场，模型最终回答至少 7 场。分支原生裁判判对，但最终数值与参考答案矛盾。"
    wall = list(lines(RUN/"phases.jsonl"))
    elapsed = (datetime.fromisoformat(wall[-1]["time"])-datetime.fromisoformat(wall[0]["time"])).total_seconds()
    return {"run":meta,"identity":read(RUN/"mini8-run.json"),"native_report_sha256":raw["report_content_sha256"],
            "primary_status_counts":raw["status_counts"],"recovered":len(recovered),"scored":len(fulfilled),
            "generated_at":datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),"wall_seconds":elapsed,
            "new":new,"previous_top50_attributed":old,"interrupted_preliminary":probe,"questions":rows}


def render(data):
    n,o,probe = (data[key] for key in ("new","previous_top50_attributed","interrupted_preliminary"))
    qs=data["questions"]
    def text(x):
        if x is None:return "—"
        if type(x) is int:return f"{x:,}"
        if isinstance(x,float):return f"{x:,.3f}".rstrip("0").rstrip(".")
        return escape(str(x))
    def table(head,rows):
        return '<div class="scroll"><table><thead><tr>'+''.join(f'<th>{escape(s)}</th>' for s in head)+'</tr></thead><tbody>'+''.join('<tr>'+''.join(f'<td>{text(x)}</td>' for x in row)+'</tr>' for row in rows)+'</tbody></table></div>'
    def quality(key):
        a=[q[key] for q in qs if q[key]["score"] is not None]; b=[r["score"] for r in a if r["passed"] is None]
        return [f'{sum(r["passed"] is True for r in a)}/{sum(r["passed"] is not None for r in a)}',sum(b)/len(b) if b else None]
    def label(r):
        if r["score"] is None:return "未评分"
        return r["score"] if r["passed"] is None else ("对" if r["passed"] else "错")
    def ck(c):
        return f'{c["hits"]}/{c["lookups"]} ({c["hits"]/c["lookups"]:.1%})' if c["lookups"] else "—"
    def stages_table(phases):
        return table(["阶段","实际请求","输入 token","输出 token","总 token","SQLite 命中 / 查询","错误"],[
            [PHASE[k],c["upstream"],c["input"],c["output"],c["tokens"],ck(c),c["errors"]] for k,c in phases.items()])
    seg=['''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Agent Memory · 不使用 LLM 写入历史 · Top 50</title><style>
*{box-sizing:border-box}body{color:#203331;background:#f4f6f4;font:15px/1.65 system-ui,sans-serif;margin:0}main{max-width:1150px;margin:auto;padding:32px clamp(16px,4vw,56px) 60px;background:white}h1{font-size:clamp(26px,4vw,38px);line-height:1.25}header{border-bottom:4px solid #22655b}h2{margin:30px 0 6px;font-size:22px}h3{margin:16px 0 4px}small{color:#526763}p{margin:6px 0 13px}.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}td,th{padding:6px 8px;border-bottom:1px solid #d9e1db;text-align:left}th{background:#e6efea;white-space:nowrap}details{border:1px solid #cddbd3;border-radius:6px;padding:9px 12px;margin:9px 0}summary,a{color:#175e54}summary{cursor:pointer;font-weight:600}.answer{white-space:pre-wrap;overflow-wrap:anywhere;border-left:3px solid #afc8bc;padding-left:12px}code{overflow-wrap:anywhere}nav{display:flex;gap:18px;flex-wrap:wrap;margin:12px 0}</style></head><body><main>
<header><small>Daily 评测　/　2026 年 11 月 27 日</small><h1>Agent Memory 原文写入 · Top 50</h1>
<p>四套语料各两题。使用原文建立新记忆库，每题直接检索 50 条，运行一次原生作答与判分。</p></header>
<nav><a href="#result">结果</a><a href="#qa">逐题回答</a><a href="#cost">阶段用量</a><a href="#method">运行记录</a></nav><h2 id="result">八题结果与实发用量</h2>''']
    seg.append(table(["版本","二元题答对","BEAM 均分 / 1","实发 LLM 请求","输入 token","输出 token","LLM 总 token"],
        [[name,*quality(key),c["upstream"],c["input"],c["output"],c["tokens"]] for name,key,c in
         (("本轮 · infer=false + 关键词分类","new",n["llm"]),("上轮 · infer=true · 归属 Top 50","old",o["llm"]))]))
    seg.append(f'<p>本轮完成 {data["scored"]}/8 次评分。从首次正式调度到补试结束用时 {text(data["wall_seconds"])} 秒，包含补试准备时间。两道 BEAM 题按评分要点给 0–1 分，其余六题按原协议判对错。已知 token 汇总服务端用量回执，含重试。本地向量另列。本轮有 {n["llm"]["missing_usage"]} 次实发请求未返回用量。</p>')
    seg.append('<h2 id="qa">逐题答案与判定</h2>')
    seg.append(table(["测试集","题目","上轮 Agent Memory","本轮 Agent Memory","本轮证据数","Resurface¹","mnemotree¹"],[
        [DATASETS[q["source"]],q["title"],label(q["old"]),label(q["new"]),q["actual_k"],
         label({"passed":None if q["source"]=="beam" else bool(q["resurface"]),"score":q["resurface"]}),
         label({"passed":None if q["source"]=="beam" else bool(q["mnemotree"]),"score":q["mnemotree"]})] for q in qs]))
    seg.append('<p>¹ 竞品和上轮 Agent Memory 的 Top 50 均引用此前结果。新评测提交更新了 LoCoMo 和 LongMemEval 的提示与判分协议，LoCoMo 还增加参考日期。旧版取 Top 200 排序的前 50 项，本轮直接检索 Top 50。跨版本成绩差同时受到这些因素影响。</p>')
    for q in qs:
        if "review_note" in q:
            seg.append('<p><strong>判分复核 · '+escape(q["title"])+'</strong>　'+escape(q["review_note"])+' 表中保留原生评分。仅将此题改判为错，六道二元题为 4/6。</p>')
    for q in qs:
        ref=" / ".join(q["references"])
        if q["correct_option"]:ref=f'选项 {q["correct_option"]} · '+ref
        seg += [f'<details class="question"><summary>{escape(DATASETS[q["source"]])} · {escape(q["title"])} · {text(label(q["new"]))}</summary>',
                f'<p><small>{escape(q["id"])} · {escape(q["protocol"])}</small></p><p>{escape(q["question"])}</p>',
                '<h3>参考答案</h3><p>'+escape(ref)+'</p>']
        if q["rubric"]:seg.append('<h3>BEAM 评分要点</h3><ul>'+''.join('<li>'+escape(x)+'</li>' for x in q["rubric"])+'</ul>')
        for key,name in (("new","本轮"),("old","上轮")):
            r=q[key];seg += [f'<h3>{name}回答 · {text(label(r))}</h3><p class="answer">{escape(r["answer"])}</p>',
                             f'<p><small>判分记录</small> {escape(r["rationale"])}</p>']
        seg.append("</details>")
    seg.append('<h2 id="cost">各阶段请求、token 与缓存</h2>')
    seg.append(table(["阶段","上轮实发","本轮实发","上轮 token","本轮 token","本轮输入","本轮输出","本轮缓存命中 / 查询"],
        [[title,o["stages"][k]["upstream"],n["stages"][k]["upstream"],o["stages"][k]["tokens"],n["stages"][k]["tokens"],
          n["stages"][k]["input"],n["stages"][k]["output"],ck(n["stages"][k])] for k,title in PHASE.items()]))
    seg.append('<p>上轮用量按原始请求分摊。保留五份历史的完整构建和八题的一次共同检索，作答与判分只计上轮 Top 20、Top 50 检查点之间实际发生的请求。上轮其他档位可能提前填充缓存。向量按输入文本统计命中率，LLM 按完整响应查找统计。</p>')
    seg.append('<h3>本轮按测试集</h3>')
    seg.append(table(["测试集","灌历史事件","LLM 实发","输入 token","输出 token","LLM 总 token","写入¹（秒）","检索¹（秒）","作答¹（秒）","判分¹（秒）"],[
        [name,sum(h["events"] for h in n["history"] if h["source"]==s)]+[sum(n["by_dataset"][s][p][f] for p in LLM) for f in ("upstream","input","output","tokens")]
        +[round(n["durations"][s][p],1) for p in LLM] for s,name in DATASETS.items()]))
    seg.append('<p>¹ 各阶段按数据集累计，查询耗时取产出最终评分的任务记录。五个历史任务并行，任务耗时之和可以超过整轮历时。</p>')
    for s,title in DATASETS.items():
        d=n["prompt_lengths"][s]
        seg += [f'<details><summary>{title} · 阶段明细与输入长度</summary>',stages_table(n["by_dataset"][s]),
                table(["有记录的 LLM 输入","均值","P50","P70","P90","P99"],[[d[k] for k in ("n","mean","p50","p70","p90","p99")]]),"</details>"]
    p=probe["llm"];a=n["llm"]
    seg += ['<h2 id="method">运行记录与核验</h2>',
            '<p>使用评测分支 <code>codex/phase-7-scheduler-campaign</code> 的提交 <code>'+escape(data["run"]["kit"])+'</code>，Agent Memory 提交 <code>'+escape(data["run"]["sut"])+'</code>。五份历史与旧轮逐条相同，八题的题目、选项、参考答案和题型均一致。</p>',
            '<p>正式运行显式传入 <code>system_metadata.infer=false</code>，将分类器由 <code>llm</code> 改为原生 <code>keyword</code>。每次写入记录了实际参数、已装配分类器和返回的记忆数，封存后与原始事件逐条对账。沿用 data1 上的完整响应与本地 BGE-M3 向量缓存。作答和裁判均沿用 DeepSeek-V4.1-Flash-1017、输出上限 65,536、关闭思考。</p>',
            f'<p>首次正式调度完成 {data["primary_status_counts"]["succeeded"]}/8 题。两道 BEAM 题遇到上游读取超时，补试复用已封存的同一份历史，依次执行，仅将每个模型调用的等待时限从 120 秒延长到 360 秒、尝试上限改为一次。补试得到 {data["recovered"]}/2 个评分。原生首次结果、补试输出及其请求台账分别保存。上表用量包括两者。</p>',
            f'<p>首次尝试只改 infer，原配置的分类器仍调用 LLM，且该角色的审计阶段名为 extract。发现后停止该尝试，保留独立目录。它留下 {p["upstream"]:,} 次 LLM 实发记录、{p["tokens"]:,} 个已知 token。首次尝试与正式运行合计记录 {p["upstream"]+a["upstream"]:,} 次实发、{p["tokens"]+a["tokens"]:,} 个已知 token。超时或中断的在途请求可能缺少服务端账单信息。</p>',
            table(["数据集","历史","原始事件","写入返回的记忆数","封存记忆数"],[[DATASETS[h["source"]],h["history"],h["events"],h["returned_units"],h["persisted_units"]] for h in n["history"]]),
            f'<p><a href="top50-metrics.json">结构化明细</a> · <a href="report.json">首次调度原生报告</a> · <a href="qa-recovery/">两题补试记录</a> · <a href="run-spec.json">运行配置</a> · <a href="phases.jsonl">阶段记录</a> · <a href="../{COMP.name}/competition-report.html">上轮竞品报告</a></p></main></body></html>']
    return "\n".join(seg)


if __name__=="__main__":
    data=collect()
    save(RUN/"top50-metrics.json",json.dumps(data,ensure_ascii=False,indent=2)+"\n")
    save(RUN/"top50-report.html",render(data))
    print("Known upstream use",[(k,data[k]["llm"]["upstream"],data[k]["llm"]["tokens"]) for k in ("new","previous_top50_attributed","interrupted_preliminary")])
