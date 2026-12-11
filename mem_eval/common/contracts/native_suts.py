"""Pure frozen source identities and semantics for native third-party engines."""

from __future__ import annotations

from typing import Any

COMMITS: dict[str, str] = {
    "resurface": "2e56bdbc9908b3798b08fde87f03a17ef9e4bc7a",
    "mnemotree": "6571649e7006bc30c721f708ca3336fbd9a9f196",
    "starwing": "66e299e027d4b57c57ce60a784b14627e699d4b9",
}
REPOSITORIES: dict[str, str] = {
    "resurface": "https://github.com/lilysttail/Resurface.git",
    "mnemotree": "https://github.com/kurcontko/mnemotree.git",
    "starwing": "https://github.com/seuclkzsd/starwingMem.git",
}

_NATIVE_PROFILES: dict[str, str] = {
    "resurface": "docker-submission;keyword+dense;neighbors=1;native-render",
    "mnemotree": "aml_options;hybrid;8000-tokens;o200k_base;chunk=1200/200;merge;neighbors=1",
    "starwing": (
        "server-textual-v1.3;16000-tokens;w_sparse=0.5;"
        "dense+sparse-required;native-cache;window-tag"
    ),
}


def native_semantics(kind: str) -> dict[str, Any]:
    """Return frozen semantic identity mapping for native engine ``kind``."""
    return {
        # This version is part of the persisted method fingerprint.
        "adapter": "native-suts-v2",
        "kind": kind,
        "commit": COMMITS[kind],
        "embedding_model": "BAAI/bge-m3",
        "embedding_dimensions": 1024,
        "internal_llm": "Qwen3.8-Flash",
        "thinking_enabled": False,
        "generative_components": "native-default-none",
        "input": "canonical-event-role-content-time-v1",
        "retrieval_input": "question_only",
        "top_n": 100,
        "native_profile": _NATIVE_PROFILES[kind],
    }


__all__ = ["COMMITS", "REPOSITORIES", "native_semantics"]
