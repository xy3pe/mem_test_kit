#!/usr/bin/env python3
"""Thin CLI for Phase 1 release identity construction and verification."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mem_eval.engine.identity.fingerprints import IdentityError
from mem_eval.engine.identity.runtime_identity import (
    IdentityBuildRequest,
    build_identity_from_request,
    check_state_identity,
    decide_resume,
    identity_fields,
    load_identity,
    verify_identity_payload,
    write_identity,
)


def _read_state(path: str | None) -> dict[str, Any] | None:
    if not path:
        return None
    state_path = Path(path)
    if not state_path.exists():
        return None
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IdentityError(f"cannot read state file: {exc}") from exc
    if not isinstance(payload, dict):
        raise IdentityError("state file must be a JSON object")
    return payload


def _build(args: argparse.Namespace) -> int:
    payload = build_identity_from_request(
        IdentityBuildRequest(
            kit_root=args.kit_root,
            deployment_root=args.deployment_root,
            sut_commit_sha=args.sut_commit,
            dataset_sha256=args.dataset_sha256,
            sample_selection_sha256=args.sample_selection_sha256,
            env=os.environ,
        )
    )
    write_identity(args.output, payload)
    print(
        "IDENTITY "
        f"kit={payload['release_identity']['commit_sha']} "
        f"sut={payload['release_identity']['sut_commit_sha']} "
        f"method={payload['method_fingerprint']} "
        f"deployment={payload['runtime_deployment_id']}"
    )
    return 0


def _fields(args: argparse.Namespace) -> int:
    payload = load_identity(args.identity_file)
    print("\t".join(identity_fields(payload)))
    return 0


def _decide(args: argparse.Namespace) -> int:
    candidate = load_identity(args.identity_file)
    decision = decide_resume(_read_state(args.state), candidate)
    print(
        "\t".join(
            (
                decision.action,
                decision.run_id,
                str(decision.attempt_id),
                decision.reason,
            )
        )
    )
    return 0


def _verify(args: argparse.Namespace) -> int:
    payload = load_identity(args.identity_file)
    verify_identity_payload(payload, args.deployment_root)
    print(
        "VERIFIED "
        f"sut={payload['release_identity']['sut_commit_sha']} "
        f"method={payload['method_fingerprint']} "
        f"deployment={payload['runtime_deployment_id']}"
    )
    return 0


def _state_check(args: argparse.Namespace) -> int:
    state = _read_state(args.state)
    if state is None:
        raise IdentityError(f"state file does not exist: {args.state}")
    identity = load_identity(args.identity_file)
    verify_identity_payload(identity, args.deployment_root)
    check_state_identity(state, identity)
    print("VERIFIED state identity matches sealed deployment")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build")
    build.add_argument("--kit-root", required=True)
    build.add_argument("--deployment-root", required=True)
    build.add_argument("--sut-commit", required=True)
    build.add_argument("--dataset-sha256", required=True)
    build.add_argument("--sample-selection-sha256", required=True)
    build.add_argument("--output", required=True)
    build.set_defaults(handler=_build)

    fields = subparsers.add_parser("fields")
    fields.add_argument("--identity-file", required=True)
    fields.set_defaults(handler=_fields)

    decide = subparsers.add_parser("decide")
    decide.add_argument("--state", required=True)
    decide.add_argument("--identity-file", required=True)
    decide.set_defaults(handler=_decide)

    verify = subparsers.add_parser("verify")
    verify.add_argument("--deployment-root", required=True)
    verify.add_argument("--identity-file", required=True)
    verify.set_defaults(handler=_verify)

    state_check = subparsers.add_parser("state-check")
    state_check.add_argument("--state", required=True)
    state_check.add_argument("--deployment-root", required=True)
    state_check.add_argument("--identity-file", required=True)
    state_check.set_defaults(handler=_state_check)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute the identity CLI and return a process exit code."""
    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.handler(args))
    except (IdentityError, OSError, ValueError, TypeError) as exc:
        print(f"identity error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
