"""Contribution scoring over the project layer of a Proof DAG.

The anti-infrastructure-weight-explosion rule is structural: every node is
classified as infrastructure (Mathlib/external material, exported as SBOM) or
project (declared in this repository). Only project nodes can earn credit, so a
proof that leans on a thousand Mathlib lemmas does not inflate anybody's score.

Within the project layer, a node's value combines four signals, each normalised to
[0, 1] before weighting:

* direct_reference - the lemma is invoked directly by a root declaration (the
  author connected it to the headline result);
* compression - how much proof term a lemma replaces by a compact statement
  (log(statement / proof), clipped at 0, so bloat scores zero);
* depth - the share of project work encapsulated below the lemma (its dependency
  subtree size), i.e. how many subgoals it dissolves at once;
* reuse - fanout among project nodes (log1p), the concept-compression gain from
  being reused later.

A node whose proof is far larger than its statement, or whose AST exceeds
max_proof_nodes, is flagged as bloat and earns no compression credit.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

SCORE_SCALE = 100.0
DEFAULT_WEIGHTS = {
    "direct_reference": 0.25,
    "compression": 0.30,
    "depth": 0.20,
    "reuse": 0.25,
}
WEIGHT_TOLERANCE = 0.01


class ScoringError(ValueError):
    """Raised when the DAG or the configuration cannot be scored."""


@dataclass(frozen=True)
class AttributionConfig:
    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    max_proof_nodes: int = 250000
    min_score: float = 1.0
    round_decimals: int = 2
    include_joint_attribution: bool = True
    bloat_ratio: float = 3.0  # proof AST > bloat_ratio * statement AST => bloat
    # P1-04 anti-farming: the whole target theorem has a fixed attribution budget,
    # so splitting a proof into many short lemmas cannot mint extra total credit.
    total_budget: float = SCORE_SCALE
    # Trivial wrappers (tiny proof bodies that dissolve no subgoal) are folded out
    # of attribution: their share is multiplied by trivial_fold_factor.
    trivial_proof_max: int = 5
    # A wrapper is only "trivial" when its statement is also tiny: a compact
    # lemma with a large statement and a short proof is real compression work,
    # not farming material.
    trivial_statement_max: int = 8
    # 'fold' means the wrapper is folded out of the attribution entirely; an
    # explicit tiny factor is available if a downstream project wants residual
    # credit instead of zero.
    trivial_fold_factor: float = 0.0
    trivial_identity_policy: str = "fold"  # fold | reject
    # P1-4: the root theorem's structural backbone keeps a guaranteed share of the
    # budget, and helpers added by the same author are aggregated with diminishing
    # marginal returns instead of summing linearly (five medium helpers could
    # otherwise take ~95% of the root author's credit).
    root_backbone_floor: float = 1.0
    root_bloat_exempt: bool = True
    helper_marginal_decay: float = 0.10

    def __post_init__(self) -> None:
        total = sum(float(self.weights.get(key, 0.0)) for key in DEFAULT_WEIGHTS)
        if abs(total - 1.0) > WEIGHT_TOLERANCE:
            raise ScoringError(f"attribution weights must sum to 1.0 (got {total:.4f})")
        for key in DEFAULT_WEIGHTS:
            if key not in self.weights:
                raise ScoringError(f"missing attribution weight {key!r}")

    @classmethod
    def from_manifest(cls, manifest: Any) -> "AttributionConfig":
        weights = manifest.weights.as_dict() if hasattr(manifest, "weights") else dict(DEFAULT_WEIGHTS)
        return cls(
            weights={key: float(value) for key, value in weights.items()},
            max_proof_nodes=int(manifest.max_proof_nodes),
            min_score=float(manifest.min_score),
            round_decimals=int(manifest.round_decimals),
            include_joint_attribution=bool(manifest.include_joint_attribution),
            trivial_identity_policy=str(getattr(manifest, "trivial_identity_policy", "fold")),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "weights": dict(self.weights),
            "max_proof_nodes": self.max_proof_nodes,
            "min_score": self.min_score,
            "round_decimals": self.round_decimals,
            "include_joint_attribution": self.include_joint_attribution,
            "bloat_ratio": self.bloat_ratio,
            "total_budget": self.total_budget,
            "trivial_proof_max": self.trivial_proof_max,
            "trivial_statement_max": self.trivial_statement_max,
            "trivial_fold_factor": self.trivial_fold_factor,
            "trivial_identity_policy": self.trivial_identity_policy,
            "root_backbone_floor": self.root_backbone_floor,
            "root_bloat_exempt": self.root_bloat_exempt,
            "helper_marginal_decay": self.helper_marginal_decay,
        }


@dataclass
class Contributor:
    name: str
    handle: str | None = None
    email: str | None = None
    score: float = 0.0
    contributions: list[dict[str, Any]] = field(default_factory=list)

    def to_frontmatter(self, round_decimals: int = 2) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": self.name}
        if self.handle:
            payload["handle"] = self.handle
        if self.email:
            payload["email"] = self.email
        payload["score"] = round(self.score, round_decimals)
        if self.contributions:
            payload["contributions"] = [
                {
                    "declaration": str(item["declaration"]),
                    "weight": round(float(item["weight"]), round_decimals),
                }
                for item in self.contributions
            ]
        return payload


@dataclass
class AttributionResult:
    contributors: list[Contributor]
    joint_attribution: str
    nodes_scored: int
    infrastructure_names: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    unattributed: list[str] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    node_scores: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "contributors": [contributor.to_frontmatter(round_decimals=4) for contributor in self.contributors],
            "joint_attribution": self.joint_attribution,
            "nodes_scored": self.nodes_scored,
            "infrastructure": list(self.infrastructure_names),
            "skipped_below_threshold": list(self.skipped),
            "unattributed_nodes": list(self.unattributed),
            "config": dict(self.config),
            "node_scores": {key: round(value, 4) for key, value in sorted(self.node_scores.items())},
        }

    def frontmatter_contributors(self, round_decimals: int = 2) -> list[dict[str, Any]]:
        return [contributor.to_frontmatter(round_decimals=round_decimals) for contributor in self.contributors]

    def render_block(self) -> str:
        lines = ["## Contributors", ""]
        for index, contributor in enumerate(self.contributors, start=1):
            lines.append(f"{index}. {contributor.name} -- {contributor.score:.2f}")
        if not self.contributors:
            lines.append("(no attributed contributors)")
        lines.append("")
        if self.joint_attribution:
            lines.append(self.joint_attribution)
        return "\n".join(lines).rstrip() + "\n"


def _subtree_sizes(nodes: dict[str, dict[str, Any]]) -> dict[str, int]:
    sizes: dict[str, int] = {}

    def visit(node_id: str, stack: tuple[str, ...]) -> int:
        if node_id in sizes:
            return sizes[node_id]
        if node_id in stack:
            return 0
        node = nodes.get(node_id)
        if node is None:
            return 0
        total = 1
        for dep in node.get("depends_on", []):
            dep_node = nodes.get(dep)
            if dep_node is None or dep_node.get("layer") != "project":
                continue
            total += visit(dep, stack + (node_id,))
        sizes[node_id] = total
        return total

    for node_id in nodes:
        visit(node_id, ())
    return sizes


def score_dag(
    dag: dict[str, Any],
    authorship: dict[str, Any],
    *,
    joint_attribution: str = "",
    config: AttributionConfig | None = None,
) -> AttributionResult:
    """Score contributors for a Proof DAG.

    authorship maps node id to a list of dicts with keys id/name/email/handle/share
    (see the attribution module). Nodes without authorship are reported as
    unattributed rather than silently credited.
    """
    cfg = config or AttributionConfig()
    nodes = {str(node["id"]): node for node in dag.get("nodes", [])}
    roots = [str(root) for root in dag.get("roots") or [dag.get("target", {}).get("name")]]
    project = {node_id: node for node_id, node in nodes.items() if node.get("layer") == "project"}
    if not project:
        raise ScoringError("DAG has no project-layer nodes to attribute")
    if roots and roots[0] not in nodes:
        raise ScoringError(f"root node {roots[0]!r} missing from DAG")

    subtree = _subtree_sizes(project)
    max_subtree = max(subtree.values()) if subtree else 1
    max_fanout = max((int(node.get("fanout", 0)) for node in project.values()), default=0)

    direct_deps = set()
    for root in roots:
        node = nodes.get(root)
        if node is None:
            continue
        for dep in node.get("depends_on", []):
            if dep in project:
                direct_deps.add(dep)

    def is_trivial_wrapper(node_id: str) -> bool:
        """A tiny proof that dissolves no subgoal earns no meaningful credit."""
        if node_id in roots:
            return False
        node = project[node_id]
        proof_size = max(0, int(node.get("proof_size", 0)))
        statement_size = max(0, int(node.get("statement_size", 0)))
        if proof_size > cfg.trivial_proof_max or statement_size > cfg.trivial_statement_max:
            return False
        project_children = [
            dep
            for dep in node.get("depends_on", [])
            if dep in project and dep != node_id
        ]
        return not project_children

    scores: dict[str, float] = {}
    for node_id, node in project.items():
        statement_size = max(0, int(node.get("statement_size", 0)))
        proof_size = max(0, int(node.get("proof_size", 0)))
        if proof_size > cfg.max_proof_nodes:
            compression_raw = 0.0
        else:
            bloat = proof_size > cfg.bloat_ratio * max(1, statement_size) and proof_size > 30
            # The root theorem aggregates the whole proof; penalising its size as
            # "bloat" would hand the entire score to the helper lemmas it invokes.
            root_bloat_exempt = cfg.root_bloat_exempt and node_id in roots
            compression_raw = 0.0 if (bloat and not root_bloat_exempt) else max(
                0.0, math.log((statement_size + 1) / (proof_size + 1))
            )
        compression = min(1.0, compression_raw / math.log(2.0)) if compression_raw else 0.0
        depth = subtree.get(node_id, 1) / max_subtree if max_subtree else 0.0
        reuse = math.log1p(int(node.get("fanout", 0))) / math.log1p(max_fanout) if max_fanout else 0.0
        direct = 1.0 if node_id in direct_deps else 0.0
        value = (
            cfg.weights["direct_reference"] * direct
            + cfg.weights["compression"] * compression
            + cfg.weights["depth"] * depth
            + cfg.weights["reuse"] * reuse
        )
        if node_id in roots:
            value = max(value, cfg.root_backbone_floor)
        if is_trivial_wrapper(node_id):
            if cfg.trivial_identity_policy == "reject":
                value = 0.0
            else:
                value *= cfg.trivial_fold_factor
        scores[node_id] = value * SCORE_SCALE

    contributor_map: dict[str, Contributor] = {}
    unattributed: list[str] = []
    for node_id, node_score in scores.items():
        shares = authorship.get(node_id) or []
        if not shares:
            unattributed.append(node_id)
            continue
        for share in shares:
            author_id = str(share.get("id") or share.get("email") or share.get("name"))
            contributor = contributor_map.get(author_id)
            if contributor is None:
                contributor = Contributor(
                    name=str(share.get("name") or author_id),
                    handle=share.get("handle"),
                    email=share.get("email"),
                )
                contributor_map[author_id] = contributor
            weight = node_score * float(share.get("share", 1.0))
            contributor.contributions.append({"declaration": node_id, "weight": weight})

    if not contributor_map:
        raise ScoringError("no node in the DAG could be attributed to a contributor")

    # P1-4: aggregate each author's nodes with diminishing marginal returns. The
    # root contribution is always paid in full; additional declarations from the
    # same author in the same target proof keep only decay^i of their raw weight,
    # so "split into five helpers" cannot multiply one author's net credit.
    for contributor in contributor_map.values():
        ordered_contributions = sorted(
            contributor.contributions,
            key=lambda item: (-float(item["weight"]), str(item["declaration"])),
        )
        total = 0.0
        for index, item in enumerate(ordered_contributions):
            factor = 1.0 if index == 0 else max(0.0, float(cfg.helper_marginal_decay)) ** index
            item["weight"] = float(item["weight"]) * factor
            total += item["weight"]
        contributor.score = total

    contributors = list(contributor_map.values())
    raw_total = sum(contributor.score for contributor in contributors)
    if cfg.total_budget and raw_total > 0:
        # Fixed attribution budget per target theorem: total credit never grows by
        # adding more (junk) lemmas, so a real prover cannot be out-farmed by
        # splitting work into twenty trivial wrappers.
        scale = float(cfg.total_budget) / raw_total
        for contributor in contributors:
            contributor.score *= scale
    for contributor in contributors:
        contributor.contributions.sort(
            key=lambda item: (-float(item["weight"]), str(item["declaration"]))
        )
        contributor.score = round(float(contributor.score), cfg.round_decimals)

    ordered = sorted(
        contributors, key=lambda c: (-c.score, c.name.casefold(), (c.handle or "").casefold())
    )
    kept: list[Contributor] = []
    skipped: list[str] = []
    for contributor in ordered:
        if contributor.score >= cfg.min_score or not kept:
            kept.append(contributor)
        else:
            skipped.append(contributor.name)

    return AttributionResult(
        contributors=kept,
        joint_attribution=joint_attribution,
        nodes_scored=len(scores),
        infrastructure_names=list(dag.get("sbom", {}).get("infrastructure", [])),
        skipped=skipped,
        unattributed=unattributed,
        config=cfg.as_dict(),
        node_scores=scores,
    )


__all__ = [
    "AttributionConfig",
    "AttributionResult",
    "Contributor",
    "DEFAULT_WEIGHTS",
    "SCORE_SCALE",
    "ScoringError",
    "score_dag",
]
