#!/usr/bin/env python3
"""Switch the internal competition Gateway router between blue and green."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Sequence

_BACKEND_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?:(?:[1-9][0-9]{0,4})$"
)
CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


class RouterSwitchError(RuntimeError):
    pass


def validate_backend(backend: str) -> str:
    value = backend.strip()
    match = _BACKEND_RE.fullmatch(value)
    if match is None:
        raise RouterSwitchError("backend must use host:port")
    port = int(value.rsplit(":", 1)[1])
    if port > 65535:
        raise RouterSwitchError("backend port must be between 1 and 65535")
    return value


def render_config(template: str, backend: str) -> str:
    backend = validate_backend(backend)
    marker = "__ACTIVE_GATEWAY__"
    if template.count(marker) != 1:
        raise RouterSwitchError("template must contain exactly one active gateway marker")
    return template.replace(marker, backend)


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def _run(runner: CommandRunner, command: Sequence[str]) -> str:
    result = runner(list(command))
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RouterSwitchError(
            f"command failed ({result.returncode}): {' '.join(command)}: {detail}"
        )
    return result.stdout


def switch_backend(
    *,
    template_path: Path,
    output_path: Path,
    backend: str,
    compose_files: Sequence[Path],
    compose_service: str,
    env_file: Path,
    health_path: str = "/health",
    runner: CommandRunner | None = None,
) -> None:
    backend = validate_backend(backend)
    if not compose_files:
        raise RouterSwitchError("at least one compose file is required")
    runner = runner or (
        lambda command: subprocess.run(
            list(command),
            check=False,
            capture_output=True,
            text=True,
        )
    )
    compose_prefix = ("docker", "compose", "--env-file", str(env_file))
    for compose_file in compose_files:
        compose_prefix += ("-f", str(compose_file))
    health_url = f"http://{backend}{health_path}"
    _run(
        runner,
        compose_prefix
        + ("exec", "-T", compose_service, "wget", "-qO-", health_url),
    )

    template = template_path.read_text(encoding="utf-8")
    previous = output_path.read_bytes() if output_path.exists() else None
    _atomic_write(output_path, render_config(template, backend))
    try:
        _run(
            runner,
            compose_prefix
            + ("exec", "-T", compose_service, "nginx", "-t"),
        )
        _run(
            runner,
            compose_prefix
            + ("exec", "-T", compose_service, "nginx", "-s", "reload"),
        )
    except Exception:
        if previous is None:
            output_path.unlink(missing_ok=True)
        else:
            _atomic_write(output_path, previous.decode("utf-8"))
        raise


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", required=True, help="active host:port")
    parser.add_argument("--template", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--compose-file",
        required=True,
        action="append",
        type=Path,
        help="Compose file, repeat in override order",
    )
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--compose-service", default="gateway-router")
    parser.add_argument("--health-path", default="/health")
    return parser


def main() -> int:
    args = _parser().parse_args()
    try:
        switch_backend(
            template_path=args.template,
            output_path=args.output,
            backend=args.backend,
            compose_files=args.compose_file,
            compose_service=args.compose_service,
            env_file=args.env_file,
            health_path=args.health_path,
        )
    except (OSError, RouterSwitchError) as exc:
        print(f"gateway router switch failed: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
