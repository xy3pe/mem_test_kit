"""Deterministic Stage DAG identities for one formal sample attempt."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from mem_eval.common.contracts.serialization import canonical_sha256


class StageGraphError(ValueError):
    """A Stage graph is malformed or a Stage input cannot be resolved."""


@dataclass(frozen=True)
class StageNode:
    """Single node in a deterministic per-sample stage DAG."""

    name: str
    dependencies: tuple[str, ...] = ()
    discriminator: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise StageGraphError("Stage name must be non-empty")
        if any(not isinstance(item, str) or not item for item in self.dependencies):
            raise StageGraphError("Stage dependencies must be non-empty strings")
        if not isinstance(self.discriminator, str):
            raise StageGraphError("Stage discriminator must be a string")


def make_stage_execution_id(
    run_id: str,
    sample_id: int,
    sample_attempt: int,
    stage_name: str,
    discriminator: str = "",
) -> str:
    """Return deterministic SHA-256 execution identifier for one stage attempt."""
    if not isinstance(sample_id, int) or isinstance(sample_id, bool) or sample_id < 0:
        raise StageGraphError("sample_id must be a non-negative integer")
    if (
        not isinstance(sample_attempt, int)
        or isinstance(sample_attempt, bool)
        or sample_attempt < 0
    ):
        raise StageGraphError("sample_attempt must be a non-negative integer")
    return canonical_sha256(
        {
            "schema_version": 1,
            "run_id": run_id,
            "sample_id": sample_id,
            "sample_attempt": sample_attempt,
            "stage_name": stage_name,
            "discriminator": discriminator,
        }
    )


@dataclass(frozen=True)
class StageGraph:
    """Validated acyclic dependency graph of evaluation stages."""

    nodes: tuple[StageNode, ...]

    def __post_init__(self) -> None:
        names = [node.name for node in self.nodes]
        if not names:
            raise StageGraphError("Stage graph must not be empty")
        if len(names) != len(set(names)):
            raise StageGraphError("Stage graph node names must be unique")
        known = set(names)
        for node in self.nodes:
            unknown = set(node.dependencies) - known
            if unknown:
                raise StageGraphError(
                    f"Stage {node.name} has unknown dependencies: {sorted(unknown)}"
                )
        self.ordered_nodes()

    def get(self, name: str) -> StageNode:
        """Look up one stage node by name."""
        for node in self.nodes:
            if node.name == name:
                return node
        raise StageGraphError(f"unknown Stage: {name}")

    def ordered_nodes(self) -> tuple[StageNode, ...]:
        """Return nodes in deterministic topological order preserving declaration ties."""
        pending = {node.name: node for node in self.nodes}
        declaration_order = {node.name: index for index, node in enumerate(self.nodes)}
        completed: list[StageNode] = []
        completed_names: set[str] = set()
        while pending:
            ready = [node for node in pending.values() if set(node.dependencies) <= completed_names]
            if not ready:
                raise StageGraphError("Stage graph contains a dependency cycle")
            ready.sort(key=lambda node: declaration_order[node.name])
            for node in ready:
                completed.append(node)
                completed_names.add(node.name)
                pending.pop(node.name)
        return tuple(completed)

    def execution_ids(
        self,
        run_id: str,
        sample_id: int,
        sample_attempt: int,
    ) -> Mapping[str, str]:
        """Compute stage execution IDs for every node in this graph."""
        return {
            node.name: make_stage_execution_id(
                run_id,
                sample_id,
                sample_attempt,
                node.name,
                node.discriminator,
            )
            for node in self.nodes
        }


def longmemeval_stage_graph(cutoffs: Iterable[int]) -> StageGraph:
    """Build the canonical LongMemEval stage DAG for the requested answer cutoffs."""
    normalized = tuple(dict.fromkeys(int(cutoff) for cutoff in cutoffs))
    if not normalized or any(cutoff <= 0 for cutoff in normalized):
        raise StageGraphError("answer cutoffs must be positive")
    nodes = [
        StageNode("sample.ingest"),
        StageNode("sample.retrieve", ("sample.ingest",)),
    ]
    for cutoff in normalized:
        nodes.append(StageNode(f"answer@{cutoff}", ("sample.retrieve",), str(cutoff)))
    for cutoff in normalized:
        nodes.append(StageNode(f"judge@{cutoff}", (f"answer@{cutoff}",), str(cutoff)))
    nodes.append(
        StageNode(
            "sample.finalize",
            tuple(f"judge@{cutoff}" for cutoff in normalized),
        )
    )
    return StageGraph(tuple(nodes))


__all__ = [
    "StageGraph",
    "StageGraphError",
    "StageNode",
    "longmemeval_stage_graph",
    "make_stage_execution_id",
]
