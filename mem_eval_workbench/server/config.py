"""Immutable runtime configuration for the FastAPI Workbench server."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_LLM_ENDPOINT = "https://llm.example.invalid/v1"
DEFAULT_LLM_MODEL = "DeepSeek-V4.1-Flash-1017"
DEFAULT_EMBED_ENDPOINT = "http://127.0.0.1:11434/v1"
DEFAULT_EMBED_MODEL = "bge-m3:567m"
DEFAULT_SUT_REPO = "https://gitcode.com/openJiuwen/agent-memory.git"
DEFAULT_SUT_REF = "mem2.0"


def default_llm_endpoint() -> str:
    """Return configured API_BASE or the desensitized default placeholder URL."""
    raw = os.environ.get("API_BASE", "").strip()
    return raw if raw else DEFAULT_LLM_ENDPOINT


def parse_public_origin(raw: str | None) -> tuple[str, str] | None:
    """Validate and normalize an optional reverse-proxy origin into (origin, netloc)."""
    if not raw or not raw.strip():
        return None
    val = raw.strip().rstrip("/")
    parsed = urlsplit(val)
    bad_scheme = parsed.scheme not in {"http", "https"} or not parsed.netloc
    has_creds = parsed.username is not None or parsed.password is not None
    has_extra = bool(parsed.path or parsed.query or parsed.fragment)
    if bad_scheme or has_creds or has_extra:
        raise ValueError(f"无效的 public_origin：{raw!r}，应为 http(s)://host[:port]")
    return f"{parsed.scheme}://{parsed.netloc}", parsed.netloc


def default_kit_root() -> Path:
    """Locate the repository root containing configs/ and mem_eval_workbench/."""
    return Path(__file__).resolve().parents[2]


def default_frontend_dir() -> Path:
    """Locate the bundled ES Module frontend asset directory."""
    return Path(__file__).resolve().parents[1] / "frontend"


@dataclass(frozen=True)
class WorkbenchConfig:
    """Immutable server configuration for ``create_app``."""

    bench: Path
    sut: Path
    root: Path
    daily_reports: Path | None = None
    kit_root: Path = field(default_factory=default_kit_root)
    frontend_dir: Path = field(default_factory=default_frontend_dir)
    host: str = "127.0.0.1"
    port: int = 8744
    public_origin: str | None = None
    max_concurrent: int = 2
    credential: str = ""
    credential_env: str = ""
    explorer_mcp_url: str = ""
    allow_local_sut: bool = False
    enable_scheduler: bool = False
    enable_warmup: bool = False
    allow_test_host: bool = True
    disk_min_free_gb: float = 1.0

    def resolved_bench(self) -> Path:
        return Path(self.bench).resolve()

    def resolved_sut(self) -> Path:
        return Path(self.sut).resolve()

    def resolved_root(self) -> Path:
        return Path(self.root).resolve()

    def resolved_kit_root(self) -> Path:
        return Path(self.kit_root).resolve()

    def resolved_daily_reports(self) -> Path:
        if self.daily_reports is not None:
            return Path(self.daily_reports).resolve()
        return (self.resolved_bench() / "reports").resolve()

    def resolved_frontend_dir(self) -> Path:
        return Path(self.frontend_dir).resolve()

    def effective_credential(self) -> str:
        if self.credential:
            return self.credential
        if self.credential_env:
            return os.environ.get(self.credential_env, "").strip()
        return ""

    def parsed_public_origin(self) -> tuple[str, str] | None:
        return parse_public_origin(self.public_origin)

    def allowed_hosts_and_origins(self) -> tuple[frozenset[str], frozenset[str]]:
        """Return trusted Host header values and Origin header values."""
        hosts = {
            f"127.0.0.1:{self.port}",
            f"localhost:{self.port}",
            f"{self.host}:{self.port}",
            "127.0.0.1",
            "localhost",
        }
        origins = {
            f"http://127.0.0.1:{self.port}",
            f"http://localhost:{self.port}",
            f"http://{self.host}:{self.port}",
        }
        if self.allow_test_host:
            hosts.update({"testserver", f"testserver:{self.port}"})
            origins.update({"http://testserver", "https://testserver"})
        pub = self.parsed_public_origin()
        if pub is not None:
            origin_str, netloc = pub
            hosts.add(netloc)
            origins.add(origin_str)
        return frozenset(hosts), frozenset(origins)
