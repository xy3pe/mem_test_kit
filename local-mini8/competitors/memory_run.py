"""Exercise the two native AML services against frozen canonical fixtures."""
import argparse
import hashlib
import itertools
import json
import os
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch
import zipfile

import httpx
from fastapi.testclient import TestClient

BASE = Path("/Volumes/data1/agent-memory-daily-bench")
FROZEN = BASE/"reports/2026-11-27-v41-mini8-warm"
ROOT = BASE/"reports/2026-11-27-mini8-competitors"
MODEL = "bge-m3:567m"
DIGEST = "7907646426070047a77226ac3e684fbbe8410524f7b4a74d02837e43f2146bab"
LOCAL = "http://127.0.0.1:11434"
ENV = BASE/"env"
VERSIONS = {"Resurface":"2e56bdbc9908b3798b08fde87f03a17ef9e4bc7a", "mnemotree":"6571649e7006bc30c721f708ca3336fbd9a9f196"}


def read(p):
    return json.loads(p.read_bytes())


def save(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2))
    tmp.replace(p)


def log(p, row):
    with p.open("a") as f:
        f.write(json.dumps({"time":datetime.now(timezone.utc).isoformat(), **row}, ensure_ascii=False)+"\n")


def slug(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def message(event):
    role, content = event["role"], event["content"]
    if role not in ("user","assistant"):
        content,role=f'[{role}] {content}',"user"
    msg={"role":role, "content":content}
    stamp=event.get("timestamp")
    if stamp:
        try:
            dt=datetime.fromisoformat(stamp.replace("Z","+00:00"))
        except ValueError:
            dt=datetime.strptime(stamp,"%B-%d-%Y")
        msg["timestamp"]=int((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()*1000)
    return msg


def tokenizer(dir_):
    data = zipfile.ZipFile(ENV/"mnemotree/benchmarks/ci/fixtures/open-model-v1.zip").read("tokenizer.tiktoken")
    assert hashlib.sha256(data).hexdigest()=="446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
    dir_.mkdir(exist_ok=True)
    url="https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
    (dir_/hashlib.sha1(url.encode()).hexdigest()).write_bytes(data)
    os.environ["TIKTOKEN_CACHE_DIR"]=str(dir_)


def main(system):
    work=ROOT/system
    work.mkdir(parents=True,exist_ok=True)
    os.umask(0o077)
    current={}
    with ExitStack() as stack:
        http=stack.enter_context(httpx.Client(timeout=120, trust_env=False))
        models=http.get(LOCAL+"/api/tags").raise_for_status().json()["models"]
        assert any(m["name"]==MODEL and m["digest"]==DIGEST for m in models)
        class Meter(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass
            def do_POST(self):
                payload=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert self.path=="/v1/embeddings" and payload["model"]==MODEL
                row={**current,"texts":len(payload["input"]),"usage":{}}
                try:
                    res=http.post(LOCAL+self.path,json=payload)
                    code,body=res.status_code,res.content
                    row["usage"]=res.json().get("usage") or {}
                except Exception as exc:
                    code,body=502,json.dumps({"error":type(exc).__name__}).encode()
                log(work/"embedding.jsonl",{**row,"status":code})
                self.send_response(code)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        meter=ThreadingHTTPServer(("127.0.0.1",0),Meter)
        threading.Thread(target=meter.serve_forever,daemon=True).start()
        stack.callback(meter.server_close);stack.callback(meter.shutdown)
        url=f"http://127.0.0.1:{meter.server_port}/v1"
        service_key="local-mini8"
        if system=="Resurface":
            sys.path.insert(0,str(ENV/system))
            from app import main as resurface
            from core.embedder import HttpEmbedder
            settings=replace(resurface.load(), db_path=str(work/"memory.sqlite"),api_key=service_key,
                             recall_paths=("keyword","dense"),rerank_enabled=False,stem_english=False,
                             neighbour_candidates=True,embed_max_concurrency=64)
            embedder=HttpEmbedder(MODEL,1024,base_url=url,batch=10,timeout_s=100,max_tokens=settings.dashscope_max_tokens)
            stack.enter_context(patch.object(resurface,"_build_embedder",return_value=embedder))
            app=resurface.make_app(settings)
            prefix=""
        else:
            tokenizer(work/"tokenizer")
            from mnemotree.engine import EvidenceEngine
            from mnemotree.providers.embeddings import OpenAIEmbedder
            from mnemotree.service.app import create_app
            from mnemotree.retrieval.packing import TiktokenCounter
            # Stable provider identity across restarts; only the loopback metering port changes.
            embedding=OpenAIEmbedder(model=MODEL,dimensions=1024,revision=DIGEST,base_url=LOCAL+"/v1",
                                     api_key="ollama",batch_size=10,timeout=100,max_attempts=3)
            embedding.base_url=url
            engine=stack.enter_context(EvidenceEngine(work/"memory.sqlite",embedder=embedding,
                                       chunk_size=1200,chunk_overlap=200,token_counter=TiktokenCounter("o200k_base")))
            app=create_app(engine,api_key=service_key,request_log=work/"service.jsonl")
            prefix="/v1/memories"
        cli=stack.enter_context(TestClient(app,headers={"Authorization":"Bearer "+service_key}))
        questions=[read(p) for p in sorted((FROZEN/"artifacts/canonical/queries").glob("*.json"))]
        manifest=read(FROZEN/"mini8-selection-manifest.json")
        save(work/"identity.json",dict(system=system,commit=VERSIONS[system],embedding=MODEL,digest=DIGEST,
                                       selection=manifest["selection_digest"],cutoffs=[10,20,50,100,200]))
        for file in sorted((FROZEN/"artifacts/canonical/histories").glob("*.json")):
            doc=read(file);h=doc["history"];src=doc["source_id"];hid=h["history_id"];uid=src+"-"+slug(hid)
            events=h["events"];state=work/("history-"+slug(hid)+".json")
            try:
                if not state.exists() or read(state)["status"]!="complete":
                    current.update(source=src,history=hid,stage="ingest",query=None)
                    tick=time.monotonic()
                    total=0
                    for sid,group in itertools.groupby(events,key=lambda x:x["session_id"]):
                        block=list(group)
                        for pos in range(0,len(block),32):
                            batch=block[pos:pos+32]
                            request={"user_id":uid,"session_id":sid,"request_id":uid+"-"+str(total),
                                     "messages":[message(evt) for evt in batch]}
                            cli.post(prefix+"/add",json=request).raise_for_status()
                            total+=len(batch)
                            log(work/"progress.jsonl",{**current,"written":total,"expected":len(events)})
                    save(state,dict(source=src,history=hid,status="complete",events=total,seconds=time.monotonic()-tick))
                for raw in questions:
                    q=raw["query"];qid=q["query_id"]
                    if raw["source_id"]!=src or q["history_id"]!=hid: continue
                    target=work/("evidence-"+slug(qid)+".json")
                    if target.exists() and read(target)["status"]=="complete":continue
                    current.update(stage="recall",source=src,history=hid,query=qid)
                    try:
                        hits=cli.post(prefix+"/search",json={"user_id":uid,"query":q["question"],"top_k":200}).raise_for_status().json()["data"]
                        if not hits or any(not hit.get("content") for hit in hits):raise ValueError("Empty evidence")
                        save(target,dict(source=src,history=hid,query=qid,status="complete",hits=hits))
                        print(system,src,qid,"evidence",len(hits),flush=True)
                    except Exception as exc:
                        save(target,dict(source=src,history=hid,query=qid,status="failed",error=str(exc)[:400]))
            except Exception as exc:
                save(state,dict(source=src,history=hid,status="failed",error=str(exc)[:400]))
                print(system,src,hid,type(exc).__name__,str(exc)[:150],flush=True)
        print(system,"retrieval finished",flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("system",choices=VERSIONS)
    main(parser.parse_args().system)
