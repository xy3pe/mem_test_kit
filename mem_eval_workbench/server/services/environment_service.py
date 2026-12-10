"""Deployment environment inventory and git checkout inspection for the Workbench."""

from __future__ import annotations

import os
import socket
import subprocess
import time
from collections.abc import Iterable, Mapping
from configparser import ConfigParser
from configparser import Error as ConfigParserError
from functools import lru_cache
from pathlib import Path
from shlex import split
from string import Template
from typing import Any

import yaml

from mem_eval_workbench.server.config import default_kit_root

CACHE_DATABASES: dict[str, str] = {
    "llm": "llm-responses.sqlite3",
    "embedding": "embedding-vectors.sqlite3",
}
_DOCKER_IMG_CACHE: dict[str, tuple[float, bool | None]] = {}
_DOCKER_IMG_TTL = 60.0


def cache_storage(directories: Iterable[Path]) -> dict[str, dict[str, int]]:
    """Measure SQLite cache bytes (including WAL/SHM/journal) across directories."""
    usage = {key: {"bytes": 0, "databases": 0} for key in CACHE_DATABASES}
    for directory in directories:
        for key, name in CACHE_DATABASES.items():
            try:
                size = (directory / name).stat().st_size
            except OSError:
                continue
            for suffix in ("-wal", "-shm", "-journal"):
                try:
                    size += (directory / f"{name}{suffix}").stat().st_size
                except OSError:
                    continue
            usage[key]["bytes"] += size
            usage[key]["databases"] += 1
    return usage


def _locate_env_catalog_file(kit_root: Path) -> Path:
    candidates = (
        kit_root / "configs" / "environments.yml",
        kit_root / "configs" / "environments.example.yml",
        kit_root / "template" / "evaluation" / "configs" / "console_environments.yml",
    )
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError("未找到环境目录配置文件 environments.example.yml")


@lru_cache(maxsize=4)
def _load_profiles_cached(path_str: str, machines_override: str) -> dict[str, Any]:
    doc = yaml.safe_load(Path(path_str).read_text(encoding="utf-8")) or {}
    if machines_override:
        items = [part.strip() for part in machines_override.split(",") if part.strip()]
        if items:
            doc["machines"] = items
    return doc


def profiles(kit_root: Path | None = None) -> dict[str, Any]:
    """Load environment profile catalog with optional MEM_EVAL_MACHINES override."""
    root = kit_root or default_kit_root()
    cfg_path = _locate_env_catalog_file(root)
    machines_env = os.environ.get("MEM_EVAL_MACHINES", "").strip()
    return _load_profiles_cached(str(cfg_path.resolve()), machines_env)


def default_environment(
    subject: str,
    bench: Path | None = None,
    *,
    kit_root: Path | None = None,
) -> dict[str, str]:
    """Return the default execution environment mapping for ``subject``."""
    catalog = profiles(kit_root)
    native = catalog["python_envs"]["competitors"]
    use_native = subject in native["subjects"] and (
        bench is None or (Path(bench) / native["executable"]).is_file()
    )
    backend = next(
        key for key, image in catalog["backends"].items() if subject in image["subjects"]
    )
    return {
        "machine": catalog["machines"][0],
        "python_env": "competitors" if use_native else "daily",
        "backend_image": backend,
    }


def validate_environment(
    value: Any,
    subject: str,
    *,
    kit_root: Path | None = None,
) -> dict[str, str]:
    """Validate execution environment fields against registered catalog entries."""
    catalog = profiles(kit_root)
    required = {"machine", "python_env", "backend_image"}
    bad_shape = not isinstance(value, Mapping) or set(value) != required
    if bad_shape or not all(isinstance(v, str) for v in value.values()):
        raise ValueError("执行环境字段不完整或格式错误")
    if value["machine"] not in catalog["machines"]:
        raise ValueError("执行机未在环境目录登记")
    checks = (
        ("python_env", "python_envs", "Python 环境"),
        ("backend_image", "backends", "检索后端镜像"),
    )
    for field_name, section, label in checks:
        supported = catalog[section].get(value[field_name], {}).get("subjects", [])
        if subject not in supported:
            raise ValueError(f"该测试对象不支持所选{label}")
    return {k: str(v) for k, v in value.items()}


def python_path(bench: Path, profile: str, *, kit_root: Path | None = None) -> Path:
    """Resolve the Python interpreter path for a named environment profile."""
    return Path(bench) / profiles(kit_root)["python_envs"][profile]["executable"]


def interpreter_info(bench: Path, profile: str, *, kit_root: Path | None = None) -> dict[str, Any]:
    """Inspect whether a configured Python virtualenv exists and read its version."""
    path = python_path(bench, profile, kit_root=kit_root)
    cfg = path.parents[1] / "pyvenv.cfg"
    version = ""
    if cfg.is_file():
        info = ConfigParser(interpolation=None)
        try:
            info.read_string("[venv]\n" + cfg.read_text(encoding="utf-8", errors="replace"))
            version = info["venv"].get("version_info") or info["venv"].get("version", "")
        except (ConfigParserError, OSError):
            version = ""
    return {
        **profiles(kit_root)["python_envs"][profile],
        "version": version,
        "installed": path.is_file(),
    }


def _docker_image_ready(image_ref: str) -> bool | None:
    if not image_ref or image_ref == "sqlite":
        return None
    now = time.monotonic()
    cached = _DOCKER_IMG_CACHE.get(image_ref)
    if cached is not None and (now - cached[0]) < _DOCKER_IMG_TTL:
        return cached[1]
    ready: bool | None = None
    try:
        res = subprocess.run(
            ["docker", "image", "inspect", image_ref],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
            check=False,
        )
        ready = res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ready = None
    _DOCKER_IMG_CACHE[image_ref] = (now, ready)
    return ready


def _find_backend_dockerfile(kit_root: Path) -> Path | None:
    candidates = (
        kit_root / "deploy" / "backend" / "Dockerfile",
        kit_root / "infra" / "backend" / "Dockerfile",
        kit_root / "local-mini8" / "backend" / "Dockerfile",
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


@lru_cache(maxsize=4)
def image_components(kit_root: Path | None = None) -> list[dict[str, str]]:
    """Extract base image component versions from the backend Dockerfile."""
    recipe = _find_backend_dockerfile(kit_root or default_kit_root())
    if recipe is None:
        return []
    components: list[dict[str, str]] = []
    build_args: dict[str, str] = {}
    name_map = {"elasticsearch": "Elasticsearch", "redis": "Redis", "milvus": "Milvus"}
    for line in recipe.read_text(encoding="utf-8").splitlines():
        directive = line.strip().split(maxsplit=1)
        if len(directive) < 2:
            continue
        instruction, value = directive[0].upper(), directive[1]
        if instruction == "ARG" and not components and "=" in value:
            key, _, default_val = value.partition("=")
            build_args[key] = default_val.strip()
        elif instruction == "FROM":
            ref = Template(split(value)[0]).substitute(build_args).partition("@")[0]
            repo, version = ref.rsplit(":", 1) if ":" in ref else (ref, "latest")
            comp_name = repo.rsplit("/", 1)[-1]
            components.append(
                {
                    "name": name_map.get(comp_name, comp_name),
                    "version": version,
                    "image": ref,
                }
            )
    return components


def inventory(bench: Path, *, kit_root: Path | None = None) -> dict[str, Any]:
    """Build the full local environment inventory for the frontend Environments page."""
    root = kit_root or default_kit_root()
    catalog = profiles(root)
    return {
        "machines": catalog["machines"],
        "hostname": socket.gethostname(),
        "python_envs": {
            key: interpreter_info(bench, key, kit_root=root) for key in catalog["python_envs"]
        },
        "backends": {
            key: {
                **spec,
                "components": [] if key == "sqlite" else image_components(root),
                "local_ready": _docker_image_ready(key),
            }
            for key, spec in catalog["backends"].items()
        },
    }


def _git_head_signature(repo: Path) -> tuple[Any, ...] | None:
    dotgit = repo / ".git"
    try:
        st = dotgit.stat()
    except OSError:
        return None
    if dotgit.is_file():
        return ("file", st.st_mtime_ns, st.st_size)
    head = dotgit / "HEAD"
    try:
        hst = head.stat()
        head_text = head.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    ref_sig = _stat_pair(dotgit / head_text[4:].strip()) if head_text.startswith("ref:") else None
    packed_sig = _stat_pair(dotgit / "packed-refs")
    return ("dir", hst.st_mtime_ns, hst.st_size, head_text, ref_sig, packed_sig)


def _stat_pair(path: Path) -> tuple[int, int] | None:
    if ".." in path.parts:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


@lru_cache(maxsize=64)
def _checkout_revision_cached(repo_str: str, sig: tuple[Any, ...]) -> str | None:
    del sig
    result = subprocess.run(
        ["git", "-C", repo_str, "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def checkout_revision(repo: str | Path) -> str | None:
    """Return the checked-out git HEAD SHA for ``repo``, or None if not a checkout."""
    repo_path = Path(repo)
    sig = _git_head_signature(repo_path)
    if sig is None:
        return None
    return _checkout_revision_cached(str(repo_path.resolve()), sig)
