"""Deployment inventory for the daily console. No remote calls or service management."""

from configparser import ConfigParser, Error as ConfigParserError
from functools import lru_cache
from pathlib import Path
from shlex import split
import socket
from string import Template
import subprocess
import time

import yaml


CACHE_DATABASES = {"llm": "llm-responses.sqlite3", "embedding": "embedding-vectors.sqlite3"}
_DOCKER_IMG_CACHE: dict[str, tuple[float, bool | None]] = {}
_DOCKER_IMG_TTL = 60.0


def cache_storage(directories):
    usage = {key: {"bytes": 0, "databases": 0} for key in CACHE_DATABASES}
    for directory in directories:
        for key, name in CACHE_DATABASES.items():
            try:
                size = (directory / name).stat().st_size
            except OSError:
                continue
            for suffix in ("-wal", "-shm", "-journal"):
                try:
                    size += (directory / (name + suffix)).stat().st_size
                except OSError:
                    pass
            usage[key]["bytes"] += size
            usage[key]["databases"] += 1
    return usage


@lru_cache(maxsize=1)
def profiles():
    path = Path(__file__).resolve().parents[1] / "configs/console_environments.yml"
    return yaml.safe_load(path.read_text(encoding="utf8"))


def default_environment(subject, bench=None):
    catalog = profiles()
    native = catalog["python_envs"]["competitors"]
    use_native = subject in native["subjects"] and (bench is None or (bench / native["executable"]).is_file())
    return {
        "machine": catalog["machines"][0],
        "python_env": "competitors" if use_native else "daily",
        "backend_image": next(key for key, image in catalog["backends"].items() if subject in image["subjects"]),
    }


def validate_environment(value, subject):
    catalog = profiles()
    if (not isinstance(value, dict) or set(value) != {"machine", "python_env", "backend_image"}
            or not all(isinstance(v, str) for v in value.values())):
        raise ValueError("执行环境字段不完整或格式错误")
    if value["machine"] not in catalog["machines"]:
        raise ValueError("执行机未在环境目录登记")
    for field, kind, label in (("python_env", "python_envs", "Python 环境"), ("backend_image", "backends", "检索后端镜像")):
        if subject not in catalog[kind].get(value[field], {}).get("subjects", []):
            raise ValueError(f"该测试对象不支持所选{label}")
    return dict(value)


def python_path(bench, profile):
    return bench / profiles()["python_envs"][profile]["executable"]


def interpreter_info(bench, profile):
    path = python_path(bench, profile)
    cfg = path.parents[1] / "pyvenv.cfg"
    version = ""
    if cfg.is_file():
        # pyvenv.cfg is a sectionless key/value file (uv uses version_info, venv uses version).
        info = ConfigParser(interpolation=None)
        try:
            info.read_string("[venv]\n" + cfg.read_text(encoding="utf8", errors="replace"))
            version = info["venv"].get("version_info") or info["venv"].get("version", "")
        except (ConfigParserError, OSError):
            version = ""
    return {**profiles()["python_envs"][profile], "version": version, "installed": path.is_file()}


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


@lru_cache(maxsize=1)
def image_components():
    recipe = Path(__file__).resolve().parents[3] / "local-mini8/backend/Dockerfile"
    components = []
    build_args = {}
    name_map = {"elasticsearch": "Elasticsearch", "redis": "Redis", "milvus": "Milvus"}
    for line in recipe.read_text(encoding="utf8").splitlines():
        directive = line.strip().split(maxsplit=1)
        if len(directive) < 2:
            continue
        instruction, value = directive
        if instruction.upper() == "ARG" and not components:
            key, sep, default = value.partition("=")
            if sep:
                build_args[key] = default.strip()
        if instruction.upper() != "FROM":
            continue
        ref = Template(split(value)[0]).substitute(build_args).partition("@")[0]
        repo, version = ref.rsplit(":", 1)
        name = repo.rsplit("/", 1)[-1]
        components.append({"name": name_map.get(name, name),
                           "version": version, "image": ref})
    return components


def inventory(bench):
    catalog = profiles()
    return {"machines": catalog["machines"],
            "hostname": socket.gethostname(),
            "python_envs": {key: interpreter_info(bench, key) for key in catalog["python_envs"]},
            "backends": {key: {**spec,
                               "components": [] if key == "sqlite" else image_components(),
                               "local_ready": _docker_image_ready(key)}
                         for key, spec in catalog["backends"].items()}}


def _git_head_signature(repo: Path):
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
    ref_sig = None
    packed_sig = None
    if head_text.startswith("ref:"):
        ref_rel = head_text[4:].strip()
        if ref_rel and not ref_rel.startswith("/") and ".." not in Path(ref_rel).parts:
            try:
                rst = (dotgit / ref_rel).stat()
                ref_sig = (rst.st_mtime_ns, rst.st_size)
            except OSError:
                pass
        try:
            pst = (dotgit / "packed-refs").stat()
            packed_sig = (pst.st_mtime_ns, pst.st_size)
        except OSError:
            pass
    return ("dir", hst.st_mtime_ns, hst.st_size, head_text, ref_sig, packed_sig)


@lru_cache(maxsize=64)
def _checkout_revision_cached(repo_str: str, sig) -> str | None:
    del sig
    result = subprocess.run(["git", "-C", repo_str, "rev-parse", "--verify", "HEAD"],
                            capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def checkout_revision(repo):
    # A missing nested checkout must not accidentally resolve to the enclosing kit.
    repo_path = Path(repo)
    sig = _git_head_signature(repo_path)
    if sig is None:
        return None
    return _checkout_revision_cached(str(repo_path.resolve()), sig)
