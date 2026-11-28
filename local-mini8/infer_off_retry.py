"""Retry timed-out QA only using each original sealed history and isolated output."""
import fcntl
import getpass
import os
import subprocess
import sys
from pathlib import Path
from infer_off import OUT, HERE, KIT, check_revision, KIT_REV, configure_cache, checkpoint, read, write_immutable
from evaluation.control.canonical_launcher import CanonicalLauncher
from evaluation.scripts.canonical_job_worker import history_build_path, query_result_path

def main():
    check_revision(KIT, KIT_REV)
    recovery=OUT/"qa-recovery"
    recovery.mkdir(exist_ok=True)
    with (recovery/".lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        key=getpass.getpass("Inference credential (hidden): ")
        assert key
        identity=read(OUT/"mini8-run.json");rid=identity["run_id"]
        os.environ.update(CANONICAL_FEATURE_ARM="infer_false",API_KEY=key,JUDGE_API_KEY=key,RUN_ID=rid,
                          CANONICAL_LLM_TIMEOUT_SECONDS="360")
        configure_cache()
        config=read(OUT/"mini8-memory.json")
        settings=config["memory_api"]["globals"]
        settings.update(qa_llm_max_attempts=1,qa_llm_attempt_timeout_seconds=360,qa_llm_deadline_seconds=365)
        new_config=recovery/"memory-runtime.json"
        write_immutable(new_config,config)
        original=OUT/"artifacts"
        queries={doc["query"]["query_id"]:(p,doc) for p in (original/"canonical/queries").glob("*.json") for doc in [read(p)]}
        histories={doc["history"]["history_id"]:(p,doc) for p in (original/"canonical/histories").glob("*.json") for doc in [read(p)]}
        checkpoint("timeout_recovery_started",model_attempts=1,read_timeout_seconds=360)
        for jobfile in sorted((OUT/"runtime/jobs").glob("*.json")):
            job=read(jobfile)["job"]
            previous=OUT/"canonical-worker/query_eval"/job["job_id"]/"outcome.json"
            if job["kind"]!="query_eval" or not previous.is_file():continue
            why=read(previous)
            if why.get("status")!="failed" or "ReadTimeout" not in why.get("error",""):continue
            qid,hid=job["query_id"],job["history_id"]
            assert not (original/query_result_path(qid)).exists()
            work=recovery/job["job_id"];work.mkdir(exist_ok=True)
            archive=recovery/"artifacts"
            target=archive/history_build_path(hid);target.parent.mkdir(parents=True,exist_ok=True)
            if not target.exists():os.link(original/history_build_path(hid),target)
            if (archive/query_result_path(qid)).exists() or (work/"outcome.json").exists():continue
            hist,doc=histories[hid]
            env=os.environ.copy()
            env.update(CanonicalLauncher._job_environment(run_id=rid,history_id=hid,sample_id=doc["sample_id"],attempt=1))
            env["LME_CLIENT_API_AUDIT_PATH"]=str(work/"api_audit.jsonl")
            cmd=[sys.executable,"-B",str(HERE/"infer_off.py"),"worker","query_eval","--job-file",str(jobfile),
                 "--history-artifact",str(hist),"--query-artifact",str(queries[qid][0]),"--output-dir",str(work),
                 "--artifact-root",str(archive),"--memory-config",str(new_config),"--run-store",str(OUT/"runtime/run_store.sqlite3"),
                 "--run-id",rid,"--method-fingerprint",identity["method_fingerprint"],"--attempt","1"]
            with (work/"worker.log").open("w") as log:
                result=subprocess.run(cmd,cwd=OUT,env=env,stdout=log,stderr=subprocess.STDOUT)
            checkpoint("timeout_recovery_query",query=qid,exit_code=result.returncode)
            print(qid,result.returncode,flush=True)
        checkpoint("timeout_recovery_finished")

if __name__=="__main__":
    os.umask(0o077)
    main()
