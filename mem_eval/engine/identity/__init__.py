"""Method, deployment, runtime policy, and release identity package."""

from __future__ import annotations

from mem_eval.engine.identity.cli import main as identity_cli_main
from mem_eval.engine.identity.fingerprints import (
    DEPLOYMENT_CONTRACT_PATH,
    DEPLOYMENT_METHOD_SOURCES_PATH,
    DISTRIBUTION_ROOTS,
    IDENTITY_SCHEMA_VERSION,
    KEY_POOL_HMAC_LABEL,
    METHOD_CONFIG_PATH,
    METHOD_SOURCES_PATH,
    MUTABLE_OVERLAY_FILES,
    IdentityError,
    _method_config_sha256,
    materialize_distribution,
    method_config_sha256,
    read_method_sources,
)
from mem_eval.engine.identity.method_identity import (
    build_method_manifest,
    method_manifest_from_payload,
    verify_method_manifest_payload,
)
from mem_eval.engine.identity.runtime_identity import (
    IdentityBuildRequest,
    ResumeDecision,
    build_deployment_contract,
    build_identity,
    build_identity_from_request,
    build_provider_policies,
    canonical_identity_sha256,
    check_state_identity,
    decide_resume,
    identity_fields,
    load_identity,
    verify_identity_payload,
    write_identity,
)

__all__ = [
    "DEPLOYMENT_CONTRACT_PATH",
    "DEPLOYMENT_METHOD_SOURCES_PATH",
    "DISTRIBUTION_ROOTS",
    "IDENTITY_SCHEMA_VERSION",
    "KEY_POOL_HMAC_LABEL",
    "METHOD_CONFIG_PATH",
    "METHOD_SOURCES_PATH",
    "MUTABLE_OVERLAY_FILES",
    "IdentityBuildRequest",
    "IdentityError",
    "ResumeDecision",
    "_method_config_sha256",
    "build_deployment_contract",
    "build_identity",
    "build_identity_from_request",
    "build_method_manifest",
    "build_provider_policies",
    "canonical_identity_sha256",
    "check_state_identity",
    "decide_resume",
    "identity_cli_main",
    "identity_fields",
    "load_identity",
    "materialize_distribution",
    "method_config_sha256",
    "method_manifest_from_payload",
    "read_method_sources",
    "verify_identity_payload",
    "verify_method_manifest_payload",
    "write_identity",
]
