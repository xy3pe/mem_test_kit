"""Serve one fixed third-party native memory system over mem2-sut-v1."""

from __future__ import annotations

import argparse
import os
import signal
from pathlib import Path

from evaluation.sut.http_service import make_server
from evaluation.sut.service_backend import NativeSUTBackend


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=("resurface", "mnemotree", "starwing"), required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--embedding-url", required=True)
    parser.add_argument("--embedding-token-env", default="EMBED_API_KEY")
    parser.add_argument("--token-env", default="MEM2_SUT_TOKEN")
    args = parser.parse_args()
    embedding_token = os.environ.get(args.embedding_token_env, "")
    token = os.environ.get(args.token_env, "")
    if not embedding_token or not token:
        parser.error("embedding and service token environment variables must be set")
    backend = NativeSUTBackend(kind=args.kind, source_root=args.source_root, root=args.root,
                               embedding_url=args.embedding_url, embedding_token=embedding_token)
    server = make_server(backend, args.host, args.port, token=token)
    def stop(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    print(f"native SUT {args.kind} listening on {args.host}:{server.server_port}", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        backend.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
