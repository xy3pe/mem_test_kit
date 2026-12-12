"""Centralized, validated daily runtime configuration and scoped env overlays.

All ``MINI8_*`` and ``DAILY_*`` runtime contract variables consumed by the
daily CLI and suite loader are parsed and validated here into explicit typed
fields, and applied strictly within per-invocation scoped overlays so process
environment state never leaks between consecutive calls.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from mem_eval.common.errors import ConfigError
from mem_eval_workbench.daily.suite_config import REPO_ROOT

DAILY_LOCAL_ENV_PATH_KEYS: frozenset[str] = frozenset(
    {
        "DAILY_BENCH_ROOT",
        "MINI8_KIT",
        "MINI8_SUT",
        "MINI8_REPORTS_ROOT",
        "MINI8_DATA",
        "MINI8_WORK",
        "MINI8_CACHE_DIR",
        "MINI8_SUITE_CONFIG",
        "MINI8_SAMPLING_CONFIG",
    }
)
DAILY_LOCAL_ENV_KEY_POOL_KEYS: frozenset[str] = frozenset(
    {
        "MINI8_PROVIDER_KEYS_FILE",
        "MINI8_PROVIDER_KEYS",
    }
)
_SHELL_ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Z][A-Z0-9_]*)=(.*)$")
_SHELL_ENV_REF_RE = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)"
)

SAMPLING_PRESET_FILES: dict[str, str] = {
    "locomo_refined_full": "configs/sampling/locomo-refined-full.yml",
    "daily_422": "configs/sampling/multi_dataset_sampling.daily-422.yml",
    "daily_862": "configs/sampling/multi_dataset_sampling.daily-862.yml",
    "daily_1152": "configs/sampling/multi_dataset_sampling.daily-1152.yml",
    "extended": "configs/sampling/multi_dataset_sampling.daily-1152.yml",
    "smoke_8": "configs/sampling/sampling.yml",
    "mini": "configs/sampling/sampling.yml",
    "daily": "configs/sampling/multi_dataset_sampling.daily.yml",
    "one": "configs/sampling/multi_dataset_sampling.console-one.yml",
    "full": "configs/sampling/multi_dataset_sampling.daily-1174.yml",
}

_CLOCK_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def prepend_sut_pythonpath(sut_root: Path | str, existing: str = "") -> str:
    """Return a ``PYTHONPATH`` string with ``sut_root`` (and ``sut_root/src`` if present) first."""
    resolved = Path(sut_root).resolve()
    prefixes: list[str] = [str(resolved)]
    src_dir = resolved / "src"
    if src_dir.is_dir():
        prefixes.append(str(src_dir))
    seen = set(prefixes)
    tail: list[str] = []
    for entry in existing.split(os.pathsep):
        item = entry.strip()
        if not item or item in seen:
            continue
        seen.add(item)
        tail.append(item)
    return os.pathsep.join([*prefixes, *tail])


def with_sut_pythonpath(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of ``env`` with ``MINI8_SUT`` prepended to ``PYTHONPATH`` when set."""
    child = dict(os.environ if env is None else env)
    sut_raw = child.get("MINI8_SUT", "").strip()
    if sut_raw:
        child["PYTHONPATH"] = prepend_sut_pythonpath(sut_raw, child.get("PYTHONPATH", ""))
    return child


def _parse_bool_env(raw: str | None, *, default: bool, key: str) -> bool:
    if raw is None or not str(raw).strip():
        return default
    text = str(raw).strip().lower()
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    raise ConfigError(f"{key} 必须是布尔值 (true/false/1/0)，收到 {raw!r}")


@dataclass(frozen=True)
class DailyRuntimeOverrides:
    """Explicit CLI/caller overrides passed into ``load_daily_runtime_config``."""

    bench: Path | None = None
    sut: Path | None = None
    reports_root: Path | None = None
    kit_root: Path | None = None
    sampling_config: Path | None = None
    sampling_preset: str = ""
    deadline_at: str = ""
    no_auto_update: bool = False
    allow_local_sut: bool = False


@dataclass(frozen=True)
class DailyRuntimeConfig:
    """Validated, explicit daily execution parameters resolved from CLI > env > defaults."""

    kit_root: Path
    bench_root: Path
    sut_root: Path
    reports_root: Path
    data_dir: Path
    work_dir: Path
    cache_dir: Path
    sampling_config: Path | None
    clear_sampling_override: bool
    deadline_at: str | None
    auto_update: bool | None
    allow_local_sut: bool

    def to_env_overlay(
        self,
        *,
        base_env: Mapping[str, str] | None = None,
        extra_updates: Mapping[str, str] | None = None,
    ) -> tuple[dict[str, str], tuple[str, ...]]:
        """Convert explicit parameters into ``(updates, unset_keys)`` for scoped execution."""
        active = os.environ if base_env is None else base_env
        updates: dict[str, str] = {
            "MINI8_KIT": str(self.kit_root),
            "DAILY_BENCH_ROOT": str(self.bench_root),
            "MINI8_SUT": str(self.sut_root),
            "MINI8_REPORTS_ROOT": str(self.reports_root),
            "MINI8_DATA": str(self.data_dir),
            "MINI8_WORK": str(self.work_dir),
            "MINI8_CACHE_DIR": str(self.cache_dir),
        }
        if self.auto_update is False:
            updates["DAILY_AUTO_UPDATE"] = "false"
        unset: list[str] = []
        if self.sampling_config is not None:
            updates["MINI8_SAMPLING_CONFIG"] = str(self.sampling_config)
        elif self.clear_sampling_override:
            unset.append("MINI8_SAMPLING_CONFIG")
        if extra_updates:
            updates.update(extra_updates)
        effective_sut = updates.get("MINI8_SUT") or str(self.sut_root)
        existing_pp = updates.get("PYTHONPATH")
        if existing_pp is None:
            existing_pp = active.get("PYTHONPATH", "")
        updates["PYTHONPATH"] = prepend_sut_pythonpath(effective_sut, existing_pp)
        return updates, tuple(unset)


def load_daily_runtime_config(
    overrides: DailyRuntimeOverrides | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> DailyRuntimeConfig:
    """Parse and validate daily runtime paths and policy from ``overrides`` over ``env``."""
    ov = overrides or DailyRuntimeOverrides()
    active = env if env is not None else os.environ

    kit_raw = str(ov.kit_root) if ov.kit_root is not None else active.get("MINI8_KIT", "").strip()
    kit_root = Path(kit_raw).resolve() if kit_raw else REPO_ROOT.resolve()

    env_bench = active.get("DAILY_BENCH_ROOT", "").strip()
    env_reports = active.get("MINI8_REPORTS_ROOT", "").strip()
    env_sut = active.get("MINI8_SUT", "").strip()

    reports_opt = (
        ov.reports_root.resolve()
        if ov.reports_root is not None
        else (Path(env_reports).resolve() if env_reports else None)
    )
    if ov.bench is not None:
        bench_root = ov.bench.resolve()
    elif env_bench:
        bench_root = Path(env_bench).resolve()
    elif reports_opt is not None:
        bench_root = reports_opt.parent.resolve()
    else:
        raise ConfigError("需要提供 --bench 或设置环境变量 DAILY_BENCH_ROOT")

    reports_root = reports_opt if reports_opt is not None else (bench_root / "reports").resolve()
    if ov.sut is not None:
        sut_root = ov.sut.resolve()
    elif env_sut:
        sut_root = Path(env_sut).resolve()
    else:
        sut_root = (bench_root / "env" / "sut").resolve()

    data_raw = active.get("MINI8_DATA", "").strip()
    work_raw = active.get("MINI8_WORK", "").strip()
    cache_raw = active.get("MINI8_CACHE_DIR", "").strip()
    data_dir = Path(data_raw).resolve() if data_raw else (bench_root / "datasets").resolve()
    work_dir = Path(work_raw).resolve() if work_raw else (bench_root / "env").resolve()
    cache_dir = Path(cache_raw).resolve() if cache_raw else (bench_root / "cache").resolve()

    sampling_config: Path | None = None
    clear_sampling_override = False
    if ov.sampling_config is not None:
        sampling_config = ov.sampling_config.resolve()
    else:
        preset = str(ov.sampling_preset or "").strip()
        if preset == "from_config":
            clear_sampling_override = True
        elif preset:
            rel = SAMPLING_PRESET_FILES.get(preset)
            if rel is None:
                raise ConfigError(f"不支持的采样档位: {preset}")
            sampling_config = (kit_root / rel).resolve()

    deadline = str(ov.deadline_at or "").strip()
    if deadline and not _CLOCK_HHMM_RE.fullmatch(deadline):
        raise ConfigError(f"deadline_at 必须是 HH:MM 格式，收到 {deadline!r}")

    allow_local_env = _parse_bool_env(
        active.get("MINI8_ALLOW_LOCAL_SUT"), default=False, key="MINI8_ALLOW_LOCAL_SUT"
    )
    return DailyRuntimeConfig(
        kit_root=kit_root,
        bench_root=bench_root,
        sut_root=sut_root,
        reports_root=reports_root,
        data_dir=data_dir,
        work_dir=work_dir,
        cache_dir=cache_dir,
        sampling_config=sampling_config,
        clear_sampling_override=clear_sampling_override,
        deadline_at=deadline or None,
        auto_update=False if ov.no_auto_update else None,
        allow_local_sut=bool(ov.allow_local_sut) or allow_local_env,
    )


@contextmanager
def scoped_daily_env(
    updates: Mapping[str, str],
    *,
    unset: Iterable[str] = (),
) -> Iterator[dict[str, str]]:
    """Temporarily apply ``updates`` and remove ``unset`` keys from ``os.environ``."""
    unset_keys = tuple(unset)
    touched = set(updates.keys()) | set(unset_keys)
    snapshot: dict[str, str | None] = {key: os.environ.get(key) for key in touched}
    try:
        for key in unset_keys:
            os.environ.pop(key, None)
        for key, value in updates.items():
            os.environ[key] = value
        yield dict(os.environ)
    finally:
        for key, old_val in snapshot.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val


def _strip_shell_quotes(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
        return val[1:-1]
    if " #" in val:
        val = val.split(" #", 1)[0].strip()
    return val


def _expand_shell_ref(
    match: re.Match[str],
    values: Mapping[str, str],
    lookup: Mapping[str, str],
) -> str:
    name = match.group(1) or match.group(3) or ""
    default_val = match.group(2) or ""
    return values.get(name) or lookup.get(name) or default_val


def parse_shell_env_file(
    path: Path,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Parse ``KEY=VALUE`` assignments from a shell ``local.env`` file safely."""
    values: dict[str, str] = {}
    lookup: dict[str, str] = dict(base_env or {})
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return values
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHELL_ENV_LINE_RE.match(line)
        if not match:
            continue
        key, val = match.group(1), _strip_shell_quotes(match.group(2))
        if "$(" in val or "`" in val:
            continue
        resolved = val
        for _ in range(3):
            next_val = _SHELL_ENV_REF_RE.sub(
                lambda m: _expand_shell_ref(m, values, lookup),
                resolved,
            ).strip()
            if next_val == resolved:
                break
            resolved = next_val
        values[key] = resolved
        lookup[key] = resolved
    return values


def load_bench_local_env(
    bench_root: Path,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Read key=value defaults from ``<bench_root>/local.env`` when present."""
    env_file = Path(bench_root) / "local.env"
    if not env_file.is_file():
        return {}
    return parse_shell_env_file(env_file, base_env=os.environ if base_env is None else base_env)


def merge_local_env_defaults(
    env: Mapping[str, str],
    local_vals: Mapping[str, str],
    *,
    skip_keys: Iterable[str] = (),
) -> dict[str, str]:
    """Return ``local_vals`` entries missing from ``env`` without clobbering overrides."""
    blocked = set(DAILY_LOCAL_ENV_PATH_KEYS) | set(skip_keys)
    if str(env.get("MINI8_DISABLE_KEY_POOL") or "").strip() == "1":
        blocked |= DAILY_LOCAL_ENV_KEY_POOL_KEYS
    additions: dict[str, str] = {}
    for key, val in local_vals.items():
        if key in blocked or not val or key in env:
            continue
        additions[key] = val
    return additions


def ensure_readable_dir(path: Path) -> Path:
    """Create ``path`` if needed and ensure ``0o755`` traversal under strict service umasks."""
    target = Path(path)
    target.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(target, 0o755)
    return target


__all__ = [
    "DAILY_LOCAL_ENV_KEY_POOL_KEYS",
    "DAILY_LOCAL_ENV_PATH_KEYS",
    "SAMPLING_PRESET_FILES",
    "DailyRuntimeConfig",
    "DailyRuntimeOverrides",
    "ensure_readable_dir",
    "load_bench_local_env",
    "load_daily_runtime_config",
    "merge_local_env_defaults",
    "parse_shell_env_file",
    "prepend_sut_pythonpath",
    "scoped_daily_env",
    "with_sut_pythonpath",
]
