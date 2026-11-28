"""Score native retrieval results with the same pinned task protocols as Agent Memory."""
import argparse
from dataclasses import replace
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import sys
import time

BASE=Path("/Volumes/data1/agent-memory-daily-bench")
ROOT=BASE/"reports/2026-11-27-mini8-competitors"
FROZEN=BASE/"reports/2026-11-27-v41-mini8-warm"
ENV=BASE/"env"
sys.path[:0]=[str(ENV),str(ENV/"kit/template"),str(ENV/"sut")]
from daily_metrics import read,save,public_error
from deepseek_worker import DailyLLMCall
from evaluation.model_access import llm_adapter
from evaluation.scripts.canonical_job_worker import (
    DEFAULT_TASK_PROTOCOL_RESOLVER, TaskProtocolRunner, _build_adapters, _load_memory_config,
    query_from_mapping, snapshot_value)
from response_transport import llm_store

DEPTHS=(10,20,50,100,200)


def slug(text):
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def commit(path,obj):
    path.parent.mkdir(parents=True,exist_ok=True)
    save(path,json.dumps(obj,ensure_ascii=False,indent=2)+"\n")


def main(retry):
    os.umask(0o077)
    key=getpass.getpass("Inference credential (hidden): ")
    if not key: raise ValueError("Missing provider key")
    os.environ.update(API_KEY=key,JUDGE_API_KEY=key)
    deployment=read(FROZEN/"cache-deployment.json")
    assert os.environ["API_BASE"]==deployment["endpoint"] and os.environ["MODEL_NAME"]==deployment["model"]
    llm_adapter.LLMCall=DailyLLMCall
    _,payload=_load_memory_config(FROZEN/"mini8-memory.json")
    all_queries=[read(p) for p in sorted((FROZEN/"artifacts/canonical/queries").glob("*.json"))]
    tasks=[(system,doc) for system in ("Resurface","mnemotree") for doc in all_queries]
    while tasks:
        remaining=[]
        for system,doc in tasks:
            q=query_from_mapping(doc["query"])
            src=doc["source_id"];folder=ROOT/system
            evidence=folder/("evidence-"+slug(q.query_id)+".json")
            hist=folder/("history-"+slug(q.history_id)+".json")
            if not evidence.exists() and not (hist.exists() and read(hist)["status"]=="failed"):
                remaining.append((system,doc));continue
            evidence_obj=read(evidence) if evidence.exists() else read(hist)
            q=replace(q,metadata={**q.metadata,"source_id":src,"query_id":q.query_id,"question_type":q.raw_family})
            protocol,binding=DEFAULT_TASK_PROTOCOL_RESOLVER.resolve(q,source_id=src)
            os.environ.update(MINI8_CACHE_DIR=str(folder/"llm-cache"),RUN_ID="competitors-"+system,LME_AUDIT_SAMPLE=q.history_id+"/1")
            llm_store()
            for k in DEPTHS:
                out=folder/"scores"/slug(q.query_id)/str(k)
                target=out/"result.json"
                if target.exists() and (read(target)["status"]=="succeeded" or not retry):continue
                row=dict(source=src,query=q.query_id,history=q.history_id,depth=k,protocol=protocol.protocol_id)
                if evidence_obj["status"]!="complete":
                    commit(target,{**row,"status":"blocked","error":evidence_obj.get("error","Missing sealed history")});continue
                contexts=[hit["content"] for hit in evidence_obj["hits"][:k]]
                out.mkdir(parents=True,exist_ok=True)
                os.environ["LME_CLIENT_API_AUDIT_PATH"]=str(out/"api_audit.jsonl")
                a,j=_build_adapters(payload,timeout_seconds=120.0)
                assert a._model==j._model==deployment["model"]
                assert a._base_url.rstrip("/")==j._base_url.rstrip("/")==deployment["endpoint"].rstrip("/")
                runner=TaskProtocolRunner(protocol=protocol,binding=binding,answer_adapter=a,judge_adapter=j)
                tick=time.monotonic()
                try:
                    result=runner.execute(q,contexts)
                    row.update(status="succeeded",answer=result.answer.answer,judge=snapshot_value(result.judge),
                               logical_prompt_tokens=result.prompt_tokens,logical_completion_tokens=result.completion_tokens)
                except Exception as exc:
                    row.update(status="failed",error=public_error(str(exc)),error_type=type(exc).__name__)
                row.update(actual_k=len(contexts),seconds=time.monotonic()-tick)
                commit(target,row)
                print(system,src,q.query_id,k,row["status"],flush=True)
        tasks=remaining
        if tasks:time.sleep(3)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--retry-failed",action="store_true")
    args=parser.parse_args()
    with (ROOT/".scoring.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        main(args.retry_failed)
