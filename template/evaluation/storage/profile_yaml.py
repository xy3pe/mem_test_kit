"""Content-addressed YAML files and immutable per-task configuration snapshots."""
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

import yaml

DIGEST = re.compile(r"[a-f0-9]{64}")
SNAPSHOT_FILE = re.compile(r"config-\d{8}T\d{12}Z-[a-f0-9]{12}\.yml")


def dump(doc):
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=True, width=4096)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_once(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            try:
                os.link(tmp, path)
            except FileExistsError:
                if path.is_symlink() or path.read_bytes() != data:
                    raise ValueError("不可变配置文件内容冲突")
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            tmp.unlink(missing_ok=True)


def store(folder, doc):
    data = dump(doc).encode()
    sha = digest(data)
    write_once(folder / (sha + ".yml"), data)
    return sha


def load(folder, sha):
    if not isinstance(sha, str) or not DIGEST.fullmatch(sha):
        raise ValueError("配置内容摘要无效")
    path = folder / (sha + ".yml")
    if path.is_symlink():
        raise ValueError("原生配置不能引用其他文件")
    data = path.read_bytes()
    if digest(data) != sha:
        raise ValueError("原生配置内容校验失败")
    return yaml.safe_load(data)


def freeze(folder, name, doc):
    data = dump(doc).encode()
    sha = digest(data)
    now = datetime.now(timezone.utc)
    file = f"config-{now:%Y%m%dT%H%M%S%fZ}-{sha[:12]}.yml"
    write_once(folder / file, data)
    return {"file": file, "name": name, "time": now.isoformat(), "sha256": sha}


def read_snapshot(folder, ref):
    filename = ref.get("file", "")
    if not SNAPSHOT_FILE.fullmatch(filename):
        raise ValueError("任务快照文件名无效")
    path = folder / filename
    if path.is_symlink():
        raise ValueError("任务快照不能引用其他文件")
    data = path.read_bytes()
    if digest(data) != ref.get("sha256"):
        raise ValueError("任务配置快照校验失败")
    return data
