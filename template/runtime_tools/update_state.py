#!/usr/bin/env python3
import json
import os
import sys
from datetime import datetime
from pathlib import Path


state, status, commit, deploy, result, workers = sys.argv[1:]
path = Path(state)
path.parent.mkdir(parents=True, exist_ok=True)
payload = {
    "updated_at": datetime.now().astimezone().isoformat(),
    "status": status,
    "commit": commit,
    "deploy": deploy,
    "result": result,
    "scheduler_max_workers": int(workers),
    "run_id": os.environ.get("RUN_ID", ""),
    "attempt_id": int(os.environ.get("ATTEMPT_ID", "1")),
    "attempt_kind": os.environ.get("ATTEMPT_KIND", ""),
    "run_date": os.environ.get("RUN_DATE", ""),
    "run_label": os.environ.get("RUN_LABEL", ""),
    "kit_commit": os.environ.get("KIT_COMMIT", ""),
    "sut_commit": os.environ.get("SUT_COMMIT", commit),
    "release_contract_sha256": os.environ.get("RELEASE_CONTRACT_SHA256", ""),
    "method_fingerprint": os.environ.get("METHOD_FINGERPRINT", ""),
    "runtime_deployment_id": os.environ.get("RUNTIME_DEPLOYMENT_ID", ""),
    "llm_policy_revision": os.environ.get("LLM_POLICY_REVISION", ""),
    "embedding_policy_revision": os.environ.get("EMBEDDING_POLICY_REVISION", ""),
    "identity_file": os.environ.get("IDENTITY_FILE", ""),
}
if path.exists():
    previous = json.loads(path.read_text())
    previous.update(payload)
    payload = previous
temporary = path.with_suffix(".tmp")
temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
temporary.replace(path)
