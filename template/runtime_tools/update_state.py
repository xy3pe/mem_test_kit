#!/usr/bin/env python3
import json
import sys
from datetime import datetime
from pathlib import Path


state, status, commit, deploy, result, num_shards = sys.argv[1:]
path = Path(state)
path.parent.mkdir(parents=True, exist_ok=True)
payload = {
    "updated_at": datetime.now().astimezone().isoformat(),
    "status": status,
    "commit": commit,
    "deploy": deploy,
    "result": result,
    "num_shards": int(num_shards),
}
if path.exists():
    previous = json.loads(path.read_text())
    previous.update(payload)
    payload = previous
path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
