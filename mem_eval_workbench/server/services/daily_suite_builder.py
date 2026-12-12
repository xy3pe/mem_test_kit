"""Target entry construction, single-task suite YAML, and multi-profile suite synthesis."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from mem_eval_workbench.server.config import DEFAULT_EMBED_ENDPOINT, DEFAULT_EMBED_MODEL
from mem_eval_workbench.server.services import model_profiles as mp_svc
from mem_eval_workbench.server.services import sampling_service as sampling
from mem_eval_workbench.server.services import system_profiles as sp_svc
from mem_eval_workbench.server.services import task_config as tcfg
from mem_eval_workbench.server.services import task_service
from mem_eval_workbench.server.services import task_store as store
from mem_eval_workbench.server.services.profile_store import locate_daily_suite_path


@dataclass(frozen=True)
class TargetBuildOptions:
    """Optional target identity and runtime overrides for ``build_target_entry``."""

    target_id: str = ""
    config_group: str = ""
    description: str = ""
    backend: Any = None
    artifact_suffix: str = ""
    model_profile: Mapping[str, Any] | None = None
    profile_metadata: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ProfileSuiteLaunchSpec:
    """Orthogonal 4D launch options for ``launch_profile_suite``."""

    sample: Any = "mini"
    model_profile_id: str | None = None
    sut_source_cfg: Mapping[str, Any] | None = None
    runtime: Mapping[str, Any] | None = None
    service_keys: Mapping[str, str] | None = None
    allow_local_sut: bool = False


def available_daily_targets(
    kit: Path,
    *,
    task_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Combine SystemProfile routine targets with fallback daily_suite.yml targets."""
    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    if task_root is not None:
        for prof in sp_svc.list_system_profiles(task_root, kit=kit, routine_only=True):
            tid = str(prof.get("routine_target_id") or prof["id"])
            if tid in seen:
                continue
            seen.add(tid)
            targets.append(
                {
                    "id": tid,
                    "name": prof["name"],
                    "subject_id": prof["subject_id"],
                    "subject_name": prof["subject_id"],
                    "config_group": prof.get("routine_config_group") or prof["id"],
                    "description": prof.get("description") or prof["name"],
                    "enabled": True,
                    "profile_id": prof["id"],
                }
            )
    if targets:
        return targets
    suite_path = locate_daily_suite_path(kit)
    if suite_path.is_file():
        doc = yaml.safe_load(suite_path.read_text(encoding="utf-8")) or {}
        for item in doc.get("targets") or []:
            tid = str(item.get("id") or "")
            if not tid or tid in seen:
                continue
            seen.add(tid)
            targets.append(
                {
                    "id": tid,
                    "name": str(item.get("description") or tid),
                    "subject_id": str(item.get("subject_id") or ""),
                    "subject_name": str(item.get("subject_name") or item.get("subject_id") or ""),
                    "config_group": str(item.get("config_group") or ""),
                    "description": str(item.get("description") or tid),
                    "enabled": bool(item.get("enabled", True)),
                    "profile_id": "",
                }
            )
    return targets


def _load_template_target(kit: Path, subject: str) -> dict[str, Any]:
    suite_path = locate_daily_suite_path(kit)
    if not suite_path.is_file():
        return {}
    try:
        doc = yaml.safe_load(suite_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    targets = doc.get("targets") or []
    matched = next(
        (t for t in targets if isinstance(t, Mapping) and t.get("subject_id") == subject),
        None,
    )
    return dict(matched) if isinstance(matched, Mapping) else {}


def _build_llm_block(
    role: Mapping[str, Any],
    cfg: Mapping[str, Any],
    qa_role: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    timeout_s = float(role.get("attempt_timeout_seconds") or role.get("timeout_seconds") or 120.0)
    qa_timeout_s = float(
        (qa_role or {}).get("attempt_timeout_seconds")
        or (qa_role or {}).get("timeout_seconds")
        or role.get("qa_timeout_seconds")
        or 180.0
    )
    return {
        "model": str(role.get("model") or cfg["model"]),
        "endpoint": str(role.get("base_url") or role.get("endpoint") or cfg["endpoint"]),
        "max_tokens": int(role.get("max_tokens") or cfg["max_tokens"]),
        "temperature": float(role.get("temperature") or 0.0),
        "thinking_enabled": bool(role.get("thinking_enabled", False)),
        "reasoning_effort": str(role.get("reasoning_effort") or ""),
        "rpm": float(role.get("rpm") or 45.0),
        "attempt_timeout_seconds": timeout_s,
        "deadline_seconds": float(role.get("deadline_seconds") or max(timeout_s, 245.0)),
        "qa_timeout_seconds": qa_timeout_s,
    }


def _build_optional_role_llm(
    role: Mapping[str, Any] | None,
    fallback_max_tokens: int,
) -> dict[str, Any] | None:
    if not isinstance(role, Mapping):
        return None
    model = str(role.get("model") or "").strip()
    endpoint = str(role.get("base_url") or role.get("endpoint") or "").strip()
    if not model or not endpoint:
        return None
    timeout_s = float(role.get("attempt_timeout_seconds") or role.get("timeout_seconds") or 120.0)
    return {
        "model": model,
        "endpoint": endpoint,
        "max_tokens": int(role.get("max_tokens") or fallback_max_tokens),
        "temperature": float(role.get("temperature") or 0.0),
        "thinking_enabled": bool(role.get("thinking_enabled", False)),
        "reasoning_effort": str(role.get("reasoning_effort") or ""),
        "rpm": float(role.get("rpm") or 45.0),
        "attempt_timeout_seconds": timeout_s,
        "deadline_seconds": float(role.get("deadline_seconds") or max(timeout_s, 245.0)),
    }


def _build_cache_policy(cfg: Mapping[str, Any]) -> dict[str, Any]:
    cache_flags = cfg.get("cache") or store.HISTORICAL_CACHE
    cache_scope = str(cfg.get("cache_scope") or "isolated")
    active_mode = "read-only" if cache_scope == "shared_ro" else "read-write"
    shared = cache_scope in {"shared", "shared_ro"}
    return {
        "llm_cache_mode": active_mode if cache_flags.get("llm", True) else "bypass",
        "embedding_cache_mode": active_mode if cache_flags.get("embedding", True) else "bypass",
        "shared_llm_cache": shared,
        "shared_embedding_cache": shared,
    }


def _build_agent_memory_params(
    folder: Path,
    cfg: Mapping[str, Any],
    opts: TargetBuildOptions,
) -> dict[str, Any]:
    overrides = dict(cfg.get("overrides") or {})
    params: dict[str, Any] = {
        "engine": cfg.get("engine", "in_memory"),
        "access_mode": cfg.get("access_mode", "sdk"),
        "infer": bool(cfg.get("infer", False)),
        "classifier": str(cfg.get("classifier") or "keyword"),
        "query_rewrite_enabled": bool(cfg.get("rewrite", False)),
        "overrides": overrides,
        "memory_overrides": overrides,
    }
    if isinstance(cfg.get("canonical_profile"), Mapping) and cfg["canonical_profile"]:
        params["canonical_profile"] = dict(cfg["canonical_profile"])
    if isinstance(cfg.get("sdk_profile"), Mapping) and cfg["sdk_profile"]:
        sdk_doc = dict(cfg["sdk_profile"])
        params["sdk_profile"] = sdk_doc
        suffix = opts.artifact_suffix
        prof_name = f"sdk-profile-{suffix}.json" if suffix else "sdk-profile.json"
        payload: dict[str, Any] = {"profile": sdk_doc}
        if opts.backend is not None:
            bhost = getattr(opts.backend, "host", "127.0.0.1") or "127.0.0.1"
            payload["bindings"] = {
                "storage": {
                    "REDIS_URL": f"redis://{bhost}:{opts.backend.redis_port}",
                    "ES_HOSTS": f"http://{bhost}:{opts.backend.es_port}",
                    "MEM_EVAL_MILVUS_URI": f"http://{bhost}:{opts.backend.milvus_port}",
                }
            }
        store.write_json(Path(folder) / prof_name, payload)
        params["sdk_profile_file"] = prof_name
    return params


def _extract_model_roles(model_profile: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if isinstance(model_profile, Mapping):
        raw_roles = model_profile.get("roles")
        if isinstance(raw_roles, Mapping):
            return raw_roles
    return {}


def build_target_entry(
    folder: Path,
    kit: Path,
    cfg: Mapping[str, Any],
    *,
    options: TargetBuildOptions | None = None,
) -> dict[str, Any]:
    """Translate a workbench task config into a validated daily-suite target entry."""
    opts = options or TargetBuildOptions()
    subject = str(cfg.get("subject_id") or "agent_memory")
    subject_type = "agent_memory" if subject == "agent_memory" else "competitor"
    template = _load_template_target(kit, subject)

    sampling_path, sampling_doc = sampling.sampling_contract(kit, cfg["sample"])
    if sampling_doc is not None:
        fname = f"sampling-{opts.artifact_suffix}.yml" if opts.artifact_suffix else "sampling.yml"
        sampling_path = Path(folder) / fname
        sampling_path.write_text(
            yaml.safe_dump(sampling_doc, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

    primary_cutoff = int(cfg.get("cutoff") or 10)
    raw_cutoffs = cfg.get("cutoffs")
    if isinstance(raw_cutoffs, (list, tuple)) and raw_cutoffs:
        cutoffs = sorted({int(c) for c in raw_cutoffs} | {primary_cutoff})
    else:
        cutoffs = [primary_cutoff]

    roles = _extract_model_roles(opts.model_profile)
    main_llm = roles.get("memory_llm") or roles.get("construction_llm") or {}
    qa_role = roles.get("qa_llm")
    judge_role = roles.get("judge_llm")
    emb = roles.get("embedding") or {}

    default_group = f"console_{Path(folder).name[:12]}"
    config_group = opts.config_group or default_group
    target_id = opts.target_id or f"{subject}__{config_group}"
    entry: dict[str, Any] = {
        "id": target_id,
        "enabled": True,
        "subject_id": subject,
        "subject_name": str(template.get("subject_name") or cfg.get("name") or subject),
        "subject_type": subject_type,
        "repository": str(template.get("repository") or ""),
        "config_group": config_group,
        "description": str(opts.description or cfg.get("name") or config_group),
        "cutoffs": cutoffs,
        "primary_cutoff": primary_cutoff,
        "workers": int(cfg.get("workers") or 1),
        "sampling_config": str(sampling_path),
        "llm": _build_llm_block(main_llm, cfg, qa_role if isinstance(qa_role, Mapping) else None),
        "embedding": {
            "model": str(emb.get("model") or DEFAULT_EMBED_MODEL),
            "endpoint": str(emb.get("base_url") or emb.get("endpoint") or DEFAULT_EMBED_ENDPOINT),
            "dimensions": int(emb.get("dimensions") or 1024),
        },
        "cache": _build_cache_policy(cfg),
    }
    qa_block = _build_optional_role_llm(qa_role, int(cfg["max_tokens"]))
    if qa_block is not None:
        entry["qa_llm"] = qa_block
    judge_block = _build_optional_role_llm(judge_role, int(cfg["max_tokens"]))
    if judge_block is not None:
        entry["judge_llm"] = judge_block

    if subject == "agent_memory":
        entry["system_params"] = _build_agent_memory_params(folder, cfg, opts)
        thinking_ov = (
            (cfg.get("canonical_profile") or {})
            .get("overrides", {})
            .get("globals.evaluation_llm_thinking", "inherit")
        )
        if thinking_ov != "inherit":
            entry["llm"]["thinking_enabled"] = thinking_ov == "enabled"
            if thinking_ov == "disabled":
                entry["llm"]["reasoning_effort"] = ""
    else:
        base_sp = dict(template.get("system_params") or {})
        base_sp.update(dict(cfg.get("system_params") or {}))
        entry["system_params"] = base_sp

    if opts.profile_metadata:
        entry["profile_metadata"] = dict(opts.profile_metadata)
    return entry


def build_fixtures_target(sample_target: Mapping[str, Any]) -> dict[str, Any]:
    """Build a disabled ``agent_memory`` helper target used to freeze canonical fixtures."""
    return {
        "id": "fixtures",
        "enabled": False,
        "subject_id": "agent_memory",
        "subject_name": "Agent Memory",
        "subject_type": "agent_memory",
        "repository": "",
        "config_group": "fixtures",
        "description": "Canonical fixture preparation target",
        "cutoffs": list(sample_target.get("cutoffs") or [50]),
        "primary_cutoff": int(sample_target.get("primary_cutoff") or 50),
        "workers": 1,
        "sampling_config": str(sample_target["sampling_config"]),
        "llm": dict(sample_target["llm"]),
        "embedding": dict(sample_target["embedding"]),
        "cache": dict(sample_target["cache"]),
        "system_params": {"infer": False, "classifier": "keyword"},
    }


def write_suite(
    folder: Path,
    kit: Path,
    cfg: Mapping[str, Any],
    *,
    options: TargetBuildOptions | None = None,
) -> Path:
    """Materialize ``suite.yml`` inside ``folder`` for the task worker."""
    target = build_target_entry(folder, kit, cfg, options=options)
    targets = (
        [target]
        if target["subject_type"] == "agent_memory"
        else [build_fixtures_target(target), target]
    )
    suite_doc = {"suite_version": 2, "timezone": "Asia/Shanghai", "targets": targets}
    suite_path = Path(folder) / "suite.yml"
    suite_path.write_text(
        yaml.safe_dump(suite_doc, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return suite_path


def _sample_preset_label(sample: Any) -> str:
    if sample == "locomo_refined_full":
        return sample
    if sample == "mini":
        return "smoke_8"
    if sample == "extended":
        return "daily_1152"
    if isinstance(sample, Mapping) and sample.get("kind") == "targeted":
        return "targeted"
    return "custom"


def _load_available_models(
    task_root: Path | None,
    *,
    kit: Path,
    bench: Path,
    fallback_dir: Path,
) -> dict[str, dict[str, Any]]:
    store_root = task_root if task_root is not None else fallback_dir
    models = mp_svc.list_model_profiles(store_root, kit=kit, bench=bench)
    return {str(m["id"]): m for m in models}


def _unique_group_slug(sp: Mapping[str, Any], idx: int, seen: set[str]) -> str:
    raw = str(sp.get("routine_config_group") or sp.get("id") or f"p{idx}")
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw).strip("_") or f"p{idx}"
    group = cleaned[:44]
    if group in seen:
        group = f"{group[:38]}_{idx}"
    seen.add(group)
    return group


def _resolve_model_for_profile(
    sp: Mapping[str, Any],
    models_by_id: Mapping[str, dict[str, Any]],
    explicit_model_id: str | None,
) -> dict[str, Any]:
    default_id = next(iter(models_by_id))
    wanted = str(explicit_model_id or sp.get("preferred_model_profile_id") or default_id).strip()
    if wanted not in models_by_id:
        raise mp_svc.ModelProfileNotFound(
            f"{sp.get('name') or sp.get('id')} 引用的模型预设 {wanted} 不存在"
        )
    return models_by_id[wanted]


def _build_runtime_env_overrides(
    used_models: Mapping[str, dict[str, Any]],
    *,
    kit: Path,
    bench: Path,
    credential: str,
    spec: ProfileSuiteLaunchSpec,
) -> dict[str, str]:
    model_envs: dict[str, dict[str, str]] = {}
    for mid, model in used_models.items():
        resolved = mp_svc.resolve_model_profile_credentials_with_local_env(
            model,
            kit=kit,
            bench=bench,
            fallback_credential=credential,
            service_keys=spec.service_keys,
        )
        model_envs[mid] = task_service.service_key_env_overrides(credential, resolved)

    if len(model_envs) == 1:
        extra_env = dict(next(iter(model_envs.values())))
    else:
        extra_env = {"MINI8_TARGET_MODEL_KEYS": json.dumps(model_envs)}

    explicit_key_override = bool(
        str((spec.service_keys or {}).get("api_key") or "").strip()
    ) or any(
        str(
            (
                (m.get("roles") or {}).get("memory_llm")
                or (m.get("roles") or {}).get("construction_llm")
                or {}
            ).get("api_key_env")
            or ""
        ).strip()
        not in {"", "API_KEY", "MINI8_PROVIDER_KEY"}
        for m in used_models.values()
    )
    if explicit_key_override:
        extra_env["MINI8_DISABLE_KEY_POOL"] = "1"

    runtime = spec.runtime or {}
    backend_mode = str(runtime.get("backend_mode") or "").strip()
    if backend_mode:
        extra_env["MINI8_BACKEND_MODE"] = backend_mode
    env_cfg = runtime.get("environment")
    if isinstance(env_cfg, Mapping) and env_cfg.get("backend_image"):
        extra_env["MINI8_BACKEND_IMAGE"] = str(env_cfg["backend_image"])
    if spec.allow_local_sut:
        extra_env["MINI8_ALLOW_LOCAL_SUT"] = "1"
    return extra_env


def synthesize_profile_suite(
    batch_dir: Path,
    system_profiles: list[Mapping[str, Any]],
    *,
    context: Any,
    spec: ProfileSuiteLaunchSpec,
) -> tuple[Path, list[str], dict[str, str], str]:
    """Write ``<batch_dir>/.console-suite/suite.yml`` and return targets + env overrides."""
    if not system_profiles:
        raise ValueError("请至少选择一个记忆方案")
    suite_dir = Path(batch_dir) / ".console-suite"
    suite_dir.mkdir(parents=True, exist_ok=True)
    models_by_id = _load_available_models(
        context.task_root,
        kit=context.kit,
        bench=context.bench,
        fallback_dir=suite_dir,
    )

    built_targets: list[dict[str, Any]] = []
    target_ids: list[str] = []
    used_models: dict[str, dict[str, Any]] = {}
    seen_groups: set[str] = set()

    for idx, sp in enumerate(system_profiles):
        model = _resolve_model_for_profile(sp, models_by_id, spec.model_profile_id)
        used_models[str(model["id"])] = model
        assembled = sp_svc.assemble_task_config(
            sp,
            model,
            spec.sample,
            sp_svc.TaskAssemblyOptions(
                runtime=spec.runtime,
                sut_source_cfg=spec.sut_source_cfg,
                bench=context.bench,
            ),
        )
        cfg = tcfg.config_from_json(
            assembled,
            context.bench,
            allow_local_sut=spec.allow_local_sut,
            kit=context.kit,
        )
        if sp.get("cutoffs"):
            cfg["cutoffs"] = list(sp["cutoffs"])
        subject = str(sp["subject_id"])
        group = _unique_group_slug(sp, idx, seen_groups)
        tid = f"{subject}__{group}"
        entry = build_target_entry(
            suite_dir,
            context.kit,
            cfg,
            options=TargetBuildOptions(
                target_id=tid,
                config_group=group,
                description=str(sp.get("description") or sp.get("name") or tid),
                artifact_suffix=f"t{idx}",
                model_profile=model,
                profile_metadata=sp_svc.profile_metadata_for_target(sp, model),
            ),
        )
        built_targets.append(entry)
        target_ids.append(tid)

    has_am = any(t["subject_type"] == "agent_memory" for t in built_targets)
    if not has_am and built_targets:
        built_targets.insert(0, build_fixtures_target(built_targets[0]))

    suite_yml = suite_dir / "suite.yml"
    suite_doc = {"suite_version": 2, "timezone": "Asia/Shanghai", "targets": built_targets}
    suite_yml.write_text(
        yaml.safe_dump(suite_doc, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    extra_env = _build_runtime_env_overrides(
        used_models,
        kit=context.kit,
        bench=context.bench,
        credential=context.credential,
        spec=spec,
    )
    return suite_yml, target_ids, extra_env, _sample_preset_label(spec.sample)
