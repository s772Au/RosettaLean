"""Refactor/synthesis integrity (RSI) gates over Proof DAGs.

The [rsi] section of rosettalean.toml (see spec/rosettalean.example.toml)
declares four anti-mediocrity gates that separate a real refactor or cross-branch
synthesis from a token rewrite:

compression_gain
    A refactor of a *verified* module must strictly improve how compactly the
    project layer states its results. The compression metric is bounded in
    [0, 1) (see compression_metric), so the gate is a relative improvement of
    that metric between the verified base DAG and the head DAG. The caller
    decides when the gate applies: it is only enforced when the caller states
    that the base artifact is verified (base_status == "verified").

cross_branch_bridge
    A verified target may not be an isolated single-branch restatement: its
    dependency closure must involve project declarations from at least two
    distinct mathematical domains. Domains come from the module path
    (theorems/<domain>/...) with a namespace fallback.

human_anchor_distance
    The target must stay close (default two dependency edges) to a node the
    caller has marked as literature-anchored (a Mathlib declaration, a textbook
    reference, ...). Anchors are supplied by the caller; the gate measures the
    shortest dependency BFS distance from the DAG roots to any anchor.

trivial_identity
    A project declaration whose proof is at most five tokens and which wraps
    nothing from the project layer is a trivial identity. Under the fold policy
    such nodes are reported so attribution can fold them away (they are not a
    failure); under reject they fail the review.

Only project-layer nodes participate in the compression and domain gates: an
infrastructure node (Mathlib material) never earns authorship, so it must not
move the metric nor manufacture a branch. The dependency BFS for human anchors
traverses the whole DAG because the anchor itself is usually infrastructure.

All values are computed from the DAG artifact; nothing here is cached or
hard-coded, and every gate reports the concrete numbers it used.
"""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

DEFAULT_MIN_COMPRESSION_GAIN = 0.15
DEFAULT_MAX_HUMAN_ANCHOR_DISTANCE = 2
DEFAULT_TRIVIAL_IDENTITY_POLICY = "fold"
TRIVIAL_PROOF_SIZE_MAX = 5
TRIVIAL_IDENTITY_POLICIES = ("fold", "reject")
THEOREMS_ROOT = "theorems"

RULE_COMPRESSION_GAIN = "compression_gain"
RULE_CROSS_BRANCH_BRIDGE = "cross_branch_bridge"
RULE_HUMAN_ANCHOR_DISTANCE = "human_anchor_distance"
RULE_TRIVIAL_IDENTITY = "trivial_identity"

CONJECTURE_RSI_LABEL = "task:conjecture-rsi"
REFACTOR_COMPRESS_LABEL = "task:refactor-compress"

_GAIN_EPSILON = 1e-12
_DOMAIN_SEPARATORS = re.compile(r"[_\s-]+")


class RsiError(ValueError):
    """Raised when a DAG cannot be evaluated by an RSI gate."""


@dataclass(frozen=True)
class RsiViolation:
    """One failed gate, with the remediation a reviewer should ask for."""

    rule: str
    message: str
    remediation: str
    node_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "message": self.message,
            "remediation": self.remediation,
            "node_id": self.node_id,
        }


@dataclass
class RsiReport:
    """Result of evaluate_rsi; serialisable via to_dict."""

    ok: bool
    violations: list[RsiViolation] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "violation_count": len(self.violations),
            "violations": [violation.to_dict() for violation in self.violations],
            "details": copy.deepcopy(self.details),
        }


# --------------------------------------------------------------------------- #
# DAG helpers
# --------------------------------------------------------------------------- #
def project_layer(dag: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the project-layer nodes of *dag*, sorted by node id.

    A node is project-layer when its layer is "project". Artifacts that
    predate the layer split (or hand-authored fixtures) may omit layer;
    those nodes are classified through sbom.project instead so the gates
    stay well-defined on minimal DAGs.
    """
    nodes = list(dag.get("nodes") or [])
    sbom_project = {str(node_id) for node_id in (dag.get("sbom") or {}).get("project", [])}
    result: list[dict[str, Any]] = []
    for node in nodes:
        node_id = str(node.get("id", ""))
        layer = node.get("layer")
        is_project = node_id in sbom_project if layer is None else layer == "project"
        if is_project:
            result.append(node)
    result.sort(key=lambda node: str(node.get("id", "")))
    return result


def _project_ids(dag: dict[str, Any]) -> set[str]:
    return {str(node.get("id", "")) for node in project_layer(dag)}


def _nodes_by_id(dag: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(node.get("id", "")): node for node in dag.get("nodes") or []}


def _target_ids(dag: dict[str, Any]) -> list[str]:
    """Target node(s) of the DAG: roots, then the declared target, then is_root."""
    nodes = dag.get("nodes") or []
    known = {str(node.get("id", "")) for node in nodes}
    candidates: list[str] = []
    for root in dag.get("roots") or []:
        root_id = str(root)
        if root_id in known and root_id not in candidates:
            candidates.append(root_id)
    target = dag.get("target") or {}
    target_name = target.get("name")
    if isinstance(target_name, str) and target_name in known and target_name not in candidates:
        candidates.append(target_name)
    if not candidates:
        candidates = sorted(
            str(node.get("id", ""))
            for node in nodes
            if node.get("is_root") and str(node.get("id", "")) in known
        )
    return candidates


def _adjacency(dag: dict[str, Any]) -> dict[str, list[str]]:
    """Dependency adjacency (dependent -> dependency), from depends_on and edges."""
    nodes = dag.get("nodes") or []
    known = {str(node.get("id", "")) for node in nodes}
    adjacency: dict[str, list[str]] = {node_id: [] for node_id in known}
    for node in nodes:
        node_id = str(node.get("id", ""))
        for dependency in node.get("depends_on") or []:
            dependency_id = str(dependency)
            if dependency_id in known and dependency_id not in adjacency[node_id]:
                adjacency[node_id].append(dependency_id)
    for edge in dag.get("edges") or []:
        source = str(edge.get("from", ""))
        destination = str(edge.get("to", ""))
        if (
            source in adjacency
            and destination in known
            and destination not in adjacency[source]
        ):
            adjacency[source].append(destination)
    return adjacency


def _closure(dag: dict[str, Any], starts: Iterable[str]) -> set[str]:
    adjacency = _adjacency(dag)
    seen: set[str] = set()
    stack = [str(start) for start in starts]
    while stack:
        current = stack.pop()
        if current in seen or current not in adjacency:
            continue
        seen.add(current)
        stack.extend(adjacency.get(current, []))
    return seen


def _shortest_distance(
    adjacency: dict[str, list[str]],
    sources: Iterable[str],
    targets: set[str],
) -> int | None:
    """Shortest directed dependency distance from *sources* to *targets*."""
    visited: set[str] = set()
    frontier: list[str] = []
    for source in sources:
        if source in targets:
            return 0
        if source in adjacency and source not in visited:
            visited.add(source)
            frontier.append(source)
    distance = 0
    while frontier:
        distance += 1
        next_frontier: list[str] = []
        for node_id in frontier:
            for dependency in adjacency.get(node_id, []):
                if dependency in targets:
                    return distance
                if dependency in visited:
                    continue
                visited.add(dependency)
                next_frontier.append(dependency)
        frontier = next_frontier
    return None


def _coerce_size(value: Any) -> int:
    if value is None:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


# --------------------------------------------------------------------------- #
# Compression
# --------------------------------------------------------------------------- #
def ast_statement_ratio(dag: dict[str, Any]) -> float:
    """Canonical v1.1 compression metric.

    Per project node the share is `statement_size / (statement_size + proof_size + 1)`;
    the DAG metric is the mean of those shares. This is the exact implementation
    behind the `ast_statement_ratio` name frozen in rosettalean.schema.json.
    """
    return compression_metric(dag)


def compression_metric(dag: dict[str, Any]) -> float:
    """Bounded compression metric of a DAG project layer.

    For every project-layer node with statement size s and proof size p::

        share(node) = s / (s + p + 1)

    This is the fraction of the node token budget spent on stating the result
    rather than proving it: it is bounded in [0, 1), higher is better, and a
    statement of size zero scores zero. The metric is the arithmetic mean of
    share(node) over the project layer, so it is bounded in [0, 1) for any
    DAG and comparable between DAGs of different size. The + 1 in the
    denominator keeps zero-size nodes finite and stops an empty proof from
    scoring a perfect 1.

    A node whose proof_size is missing or None carries no evidence of
    compression; per the fallback rule its proof size is taken to equal
    statement_size (p = s), i.e. share = s / (2*s + 1). This keeps
    incomplete artifacts from inflating the metric.

    Raises:
        RsiError: the DAG has no project-layer node, so the metric is undefined.
    """
    project_nodes = project_layer(dag)
    if not project_nodes:
        raise RsiError("compression metric is undefined: DAG has no project-layer nodes")
    shares: list[float] = []
    for node in project_nodes:
        statement_size = _coerce_size(node.get("statement_size"))
        raw_proof_size = node.get("proof_size")
        proof_size = statement_size if raw_proof_size is None else _coerce_size(raw_proof_size)
        shares.append(statement_size / (statement_size + proof_size + 1))
    return sum(shares) / len(shares)


def _relative_gain(base_metric: float, head_metric: float) -> float:
    """Relative metric improvement; inf when the base metric is zero."""
    if base_metric > 0:
        return (head_metric - base_metric) / base_metric
    if head_metric > 0:
        return math.inf
    return 0.0


def check_compression_gain(
    base_dag: dict[str, Any],
    head_dag: dict[str, Any],
    min_gain: float,
) -> RsiViolation | None:
    """Enforce a minimum relative compression improvement from base to head.

    The caller decides applicability: this check is meaningful only when
    *base_dag* is the DAG of a verified base artifact, so evaluate_rsi skips
    it otherwise.

    gain = (head_metric - base_metric) / base_metric (fractional, not percent).
    A zero base metric with a positive head metric is unbounded improvement and
    passes; both zero is a gain of 0.0.

    Returns:
        None when gain >= min_gain; otherwise a violation whose message
        reports the base metric, head metric and required gain.
    """
    min_gain = float(min_gain)
    if not 0.0 <= min_gain <= 1.0:
        raise RsiError(f"min_compression_gain must lie in [0, 1] (got {min_gain!r})")
    base_metric = compression_metric(base_dag)
    head_metric = compression_metric(head_dag)
    gain = _relative_gain(base_metric, head_metric)
    if gain + _GAIN_EPSILON >= min_gain:
        return None
    gain_text = "unbounded (base metric is zero)" if math.isinf(gain) else f"{gain:.4f}"
    message = (
        f"required compression gain {min_gain:.4f} not met: base metric "
        f"{base_metric:.4f}, head metric {head_metric:.4f}, relative improvement "
        f"{gain_text}"
    )
    remediation = (
        "Refactor the head proof so the project-layer compression metric improves "
        f"by at least {min_gain:.4f} relative to the verified base "
        f"(base {base_metric:.4f}); reduce proof-term size instead of growing the "
        "statement or adding wrapper declarations."
    )
    return RsiViolation(
        rule=RULE_COMPRESSION_GAIN,
        message=message,
        remediation=remediation,
        node_id=None,
    )


# --------------------------------------------------------------------------- #
# Cross-branch bridge
# --------------------------------------------------------------------------- #
def _split_module_path(module: Any) -> list[str]:
    if module is None:
        return []
    text = str(module).strip()
    if not text:
        return []
    text = text.replace("\\", "/")
    if text.endswith(".lean"):
        text = text[: -len(".lean")]
    return [part for part in re.split(r"[./]", text) if part]


def _module_domain(module: Any) -> str | None:
    """Domain listed directly after the theorems root in a module path."""
    parts = _split_module_path(module)
    for index, part in enumerate(parts[:-1]):
        if part.casefold() == THEOREMS_ROOT:
            domain = parts[index + 1].strip()
            return domain.casefold() if domain else None
    return None


def _namespace_domain(node_id: str) -> str | None:
    """Enclosing namespace segment of a qualified node id, as a domain fallback."""
    parts = [part for part in str(node_id).split(".") if part]
    if len(parts) < 2:
        return None
    namespace = parts[:-1]
    # The first namespace segment is normally the project umbrella (e.g.
    # OpenPolymath); prefer the segment that encloses the declaration.
    candidate = namespace[1] if len(namespace) >= 2 else namespace[0]
    candidate = candidate.strip()
    return candidate.casefold() if candidate else None


def node_domain(node: dict[str, Any]) -> str | None:
    """Mathematical branch/domain of a node.

    Primary rule: the path segment directly after theorems in module
    (theorems.number_theory.infinitude_of_primes -> number_theory,
    theorems/number_theory/primes.lean -> number_theory).
    Fallback when the module is missing or not under the theorems root: the
    declaration enclosing namespace segment (OpenPolymath.NumberTheory.foo
    -> numbertheory). Domains compare after case-folding and removing
    _, - and space separators, so module and namespace spellings of the same
    branch agree.
    """
    return _module_domain(node.get("module")) or _namespace_domain(str(node.get("id", "")))


def _domain_key(domain: str) -> str:
    return _DOMAIN_SEPARATORS.sub("", domain.casefold())


def _project_domains(dag: dict[str, Any], targets: Iterable[str]) -> list[str]:
    """Distinct domains of project-layer nodes in the dependency closure of *targets*."""
    project_ids = _project_ids(dag)
    nodes_by_id = _nodes_by_id(dag)
    closure = _closure(dag, targets)
    domains: dict[str, str] = {}
    for node_id in sorted(closure):
        if node_id not in project_ids:
            continue
        node = nodes_by_id.get(node_id)
        if node is None:
            continue
        domain = node_domain(node)
        if not domain:
            continue
        domains.setdefault(_domain_key(domain), domain)
    return [domains[key] for key in sorted(domains)]


def check_cross_branch_bridge(
    dag: dict[str, Any],
    target_ids: Iterable[str] | None = None,
) -> RsiViolation | None:
    """Require the target closure to span at least two mathematical domains.

    *target_ids* defaults to the DAG roots (see roots / target.name /
    is_root). Only project-layer nodes inside the dependency closure
    contribute domains; infrastructure material cannot manufacture a branch.

    Returns:
        None when at least two distinct domains are present, otherwise a
        violation listing the domains that were found. Raises RsiError
        when no target node can be resolved.
    """
    targets = [str(target) for target in target_ids] if target_ids is not None else _target_ids(dag)
    if not targets:
        raise RsiError("cross-branch bridge gate has no target node to inspect")
    known = {str(node.get("id", "")) for node in dag.get("nodes") or []}
    missing = [target for target in targets if target not in known]
    if missing:
        raise RsiError(f"target node(s) not present in DAG: {', '.join(missing)}")
    domains = _project_domains(dag, targets)
    if len(domains) >= 2:
        return None
    domain_text = ", ".join(domains) if domains else "none derivable"
    message = (
        f"target closure spans {len(domains)} mathematical domain(s) [{domain_text}]; "
        "the cross-branch bridge requires at least 2 distinct domains "
        "(project modules under theorems/<domain>/ or their namespaces)"
    )
    remediation = (
        "Connect the target to project-layer declarations from a second mathematical "
        "branch (e.g. an algebraic identity used by a number-theory statement), "
        "instead of restating a single-domain result in new words. Set "
        "[rsi].require_cross_branch_bridge = false only for genuinely single-branch "
        "modules."
    )
    return RsiViolation(
        rule=RULE_CROSS_BRANCH_BRIDGE,
        message=message,
        remediation=remediation,
        node_id=targets[0] if len(targets) == 1 else None,
    )


# --------------------------------------------------------------------------- #
# Human anchor distance
# --------------------------------------------------------------------------- #
def check_human_anchor_distance(
    dag: dict[str, Any],
    max_distance: int = DEFAULT_MAX_HUMAN_ANCHOR_DISTANCE,
    anchors: Iterable[str] | None = None,
) -> RsiViolation | None:
    """Require a literature-anchored node within *max_distance* dependency edges.

    The BFS starts at the DAG target node(s), follows depends_on/edge
    dependencies, and looks for any node id the caller supplied in *anchors*
    (anchors are node ids the caller has independently tied to the literature,
    e.g. a Mathlib declaration). The anchor itself may be infrastructure.

    Returns:
        None when some anchor is at distance <= max_distance (a target
        that is itself anchored is distance 0); otherwise a violation reporting
        the nearest reachable anchor distance (or that the DAG has no dependency
        edges to traverse, or that no anchors were supplied).
    """
    max_distance = int(max_distance)
    if max_distance < 0:
        raise RsiError(f"max_human_anchor_distance must be >= 0 (got {max_distance!r})")
    anchors_set = {str(anchor) for anchor in anchors or ()}
    targets = _target_ids(dag)
    if not targets:
        raise RsiError("human-anchor distance gate has no target node to inspect")
    known = {str(node.get("id", "")) for node in dag.get("nodes") or []}
    missing = [target for target in targets if target not in known]
    if missing:
        raise RsiError("target node(s) not present in DAG: " + ", ".join(missing))
    adjacency = _adjacency(dag)
    distance = _shortest_distance(adjacency, targets, anchors_set) if anchors_set else None
    if distance is not None and distance <= max_distance:
        return None
    has_dependency_edges = any(adjacency.values())
    if not has_dependency_edges:
        message = (
            "DAG has no dependency edges to traverse from the target node(s) "
            f"({', '.join(targets)}); a literature anchor can never be reached"
        )
        remediation = (
            "Record the target real dependencies in the Proof DAG (depends_on or "
            "edges) and mark at least one cited literature declaration as an anchor."
        )
    elif not anchors_set:
        message = (
            "no anchored node ids were supplied, so the human-anchor distance gate "
            f"cannot be met for target ({', '.join(targets)})"
        )
        remediation = (
            "Supply at least one literature-anchored node id (for example the Mathlib "
            "declaration the target rests on) via anchors or --anchor-file."
        )
    elif distance is not None:
        message = (
            f"nearest literature anchor is {distance} dependency edge(s) from the "
            f"target ({', '.join(targets)}), exceeding the maximum of {max_distance}"
        )
        remediation = (
            "Cite a literature anchor closer to the target (within "
            f"{max_distance} dependency edge(s)) or bridge the gap with an explicit "
            "project-layer lemma that references the anchored material."
        )
    else:
        message = (
            "no literature anchor is reachable from the target "
            f"({', '.join(targets)}) anywhere in the DAG dependency closure"
        )
        remediation = (
            "Mark the cited literature/material node as an anchor or add the missing "
            "dependency edge that connects the target to it."
        )
    return RsiViolation(
        rule=RULE_HUMAN_ANCHOR_DISTANCE,
        message=message,
        remediation=remediation,
        node_id=targets[0] if len(targets) == 1 else None,
    )


# --------------------------------------------------------------------------- #
# Trivial identities
# --------------------------------------------------------------------------- #
def trivial_identities(dag: dict[str, Any]) -> list[str]:
    """Project-layer nodes that are trivial wrappers (candidates for folding).

    A node qualifies when its proof_size is at most TRIVIAL_PROOF_SIZE_MAX
    tokens and none of its direct dependencies is a project-layer node.
    Infrastructure dependencies are allowed: forwarding a Mathlib lemma is
    exactly the wrapper shape this policy is about. Nodes with an unknown
    (None) proof size are not flagged, because triviality cannot be
    established from the artifact.

    Returns:
        Sorted node ids of the qualifying declarations.
    """
    project_ids = _project_ids(dag)
    adjacency = _adjacency(dag)
    nodes_by_id = _nodes_by_id(dag)
    trivial: list[str] = []
    for node_id in sorted(project_ids):
        node = nodes_by_id[node_id]
        raw_proof_size = node.get("proof_size")
        if raw_proof_size is None:
            continue
        if _coerce_size(raw_proof_size) > TRIVIAL_PROOF_SIZE_MAX:
            continue
        project_dependencies = [dep for dep in adjacency.get(node_id, []) if dep in project_ids]
        if project_dependencies:
            continue
        trivial.append(node_id)
    return trivial


# --------------------------------------------------------------------------- #
# Aggregate evaluation
# --------------------------------------------------------------------------- #
def evaluate_rsi(
    dag: dict[str, Any],
    *,
    min_compression_gain: float = DEFAULT_MIN_COMPRESSION_GAIN,
    require_cross_branch_bridge: bool = True,
    max_human_anchor_distance: int = DEFAULT_MAX_HUMAN_ANCHOR_DISTANCE,
    trivial_identity_policy: str = DEFAULT_TRIVIAL_IDENTITY_POLICY,
    base_dag: dict[str, Any] | None = None,
    base_status: str | None = None,
    anchors: Iterable[str] | None = None,
    target_ids: Iterable[str] | None = None,
    applies_to_labels: Iterable[str] | None = None,
    labels: Iterable[str] | None = None,
    unchanged_source_dependencies: Iterable[str] = (),
) -> RsiReport:
    """Evaluate every RSI gate for one DAG and return a structured report.

    Gate applicability:

    * compression_gain is enforced only when base_status == "verified"
      and *base_dag* is supplied; otherwise it is recorded as skipped (with
      the reason) in details["gates"]["compression_gain"].
    * cross_branch_bridge is enforced when require_cross_branch_bridge is
      true; *target_ids* selects the closure (defaults to the DAG roots).
    * human_anchor_distance is enforced when *anchors* is supplied (non-empty);
      otherwise it is recorded as skipped. The BFS starts from the DAG roots.
    * trivial_identity always runs: fold reports the ids in details without
      failing, reject turns them into a violation.

    Returns:
        RsiReport with ok, violations and details (config, metrics, per-gate
        status, domains, distances and folded ids). Every number in the report
        is computed from the DAGs, not estimated.
    """
    try:
        min_gain = float(min_compression_gain)
    except (TypeError, ValueError) as exc:
        raise RsiError(f"min_compression_gain must be a number (got {min_compression_gain!r})") from exc
    if not 0.0 <= min_gain <= 1.0:
        raise RsiError(f"min_compression_gain must lie in [0, 1] (got {min_gain!r})")
    try:
        max_distance = int(max_human_anchor_distance)
    except (TypeError, ValueError) as exc:
        raise RsiError(
            f"max_human_anchor_distance must be an integer (got {max_human_anchor_distance!r})"
        ) from exc
    if max_distance < 0:
        raise RsiError(f"max_human_anchor_distance must be >= 0 (got {max_distance!r})")
    policy = str(trivial_identity_policy)
    if policy not in TRIVIAL_IDENTITY_POLICIES:
        raise RsiError(
            f"trivial_identity_policy must be one of {TRIVIAL_IDENTITY_POLICIES} (got {policy!r})"
        )

    configured_labels = [str(label) for label in (applies_to_labels or []) if str(label).strip()]
    active_labels = [str(label) for label in (labels or []) if str(label).strip()]
    configured_cf = {label.casefold() for label in configured_labels}
    active_cf = {label.casefold() for label in active_labels}
    # P1-1: RSI gates are opt-in by PR/issue label. Without labels the caller is
    # explicitly out of scope only when it supplied an empty list; callers that
    # pass None keep the historical unconditional behaviour (CLI/tests).
    in_scope = True
    if labels is not None and configured_cf:
        in_scope = bool(active_cf & configured_cf)
    matched_cf = (active_cf & configured_cf) if (labels is not None and configured_cf) else active_cf
    refactor_only = (
        in_scope
        and labels is not None
        and REFACTOR_COMPRESS_LABEL in matched_cf
        and (
            matched_cf == {REFACTOR_COMPRESS_LABEL}
            if configured_cf
            else CONJECTURE_RSI_LABEL not in active_cf
        )
    )

    requested_targets = (
        [str(target) for target in target_ids] if target_ids is not None else None
    )
    effective_targets = requested_targets if requested_targets is not None else _target_ids(dag)
    anchor_ids = sorted({str(anchor) for anchor in anchors}) if anchors is not None else []
    violations: list[RsiViolation] = []
    out_of_scope: list[dict[str, Any]] = []

    # -- compression gain ---------------------------------------------------
    compression: dict[str, Any] = {
        "status": "skipped",
        "metric": "ast_statement_ratio",
        "formula": "mean over project nodes of statement_size / (statement_size + proof_size + 1)",
        "base_metric": None,
        "head_metric": None,
        "gain": None,
        "gain_unbounded": False,
        "required": min_gain,
        "reason": None,
    }
    head_metric: float | None = None
    try:
        head_metric = compression_metric(dag)
    except RsiError as exc:
        compression["head_metric_error"] = str(exc)
    else:
        compression["head_metric"] = head_metric

    if base_status != "verified":
        compression["reason"] = (
            f"compression gate requires base_status == verified (got {base_status!r})"
        )
    elif base_dag is None:
        compression["reason"] = "compression gate requires a base DAG for the verified base"
    else:
        try:
            base_metric = compression_metric(base_dag)
            compression["base_metric"] = base_metric
            violation = check_compression_gain(base_dag, dag, min_gain)
        except RsiError as exc:
            compression["status"] = "failed"
            compression["reason"] = str(exc)
            violations.append(
                RsiViolation(
                    rule=RULE_COMPRESSION_GAIN,
                    message=f"compression gain gate cannot be evaluated: {exc}",
                    remediation=(
                        "Provide a verified base DAG and a head DAG that both have "
                        "project-layer nodes with statement/proof sizes."
                    ),
                    node_id=None,
                )
            )
        else:
            if head_metric is None:  # pragma: no cover - implied by check success
                compression["status"] = "failed"
                compression["reason"] = "head DAG has no project-layer nodes"
                violations.append(
                    RsiViolation(
                        rule=RULE_COMPRESSION_GAIN,
                        message=(
                            "compression gain gate cannot be evaluated: head DAG has "
                            "no project-layer nodes"
                        ),
                        remediation="Attach a head DAG with project-layer nodes and sizes.",
                        node_id=None,
                    )
                )
            else:
                gain = _relative_gain(base_metric, head_metric)
                if math.isinf(gain):
                    compression["gain_unbounded"] = True
                else:
                    compression["gain"] = gain
                if violation is None:
                    compression["status"] = "passed"
                else:
                    compression["status"] = "failed"
                    violations.append(violation)

    # -- cross-branch bridge ------------------------------------------------
    cross_enabled = bool(require_cross_branch_bridge)
    cross: dict[str, Any] = {
        "status": "disabled" if not cross_enabled else "skipped",
        "domains": [],
        "target_ids": effective_targets,
        "reason": None,
    }
    cross["domains"] = _project_domains(dag, effective_targets) if effective_targets else []
    if cross_enabled:
        try:
            cross_violation = check_cross_branch_bridge(dag, requested_targets)
        except RsiError as exc:
            cross["status"] = "failed"
            cross["reason"] = str(exc)
            violations.append(
                RsiViolation(
                    rule=RULE_CROSS_BRANCH_BRIDGE,
                    message=f"cross-branch bridge gate cannot be evaluated: {exc}",
                    remediation=(
                        "Make sure the DAG has a root node present in nodes and pass "
                        "target_ids only for node ids that exist in the DAG."
                    ),
                    node_id=None,
                )
            )
        else:
            if cross_violation is None:
                cross["status"] = "passed"
                if refactor_only:
                    cross["scope"] = "refactor_single_branch"
            elif refactor_only:
                # Single-domain [Refactor-Compress] PRs optimize existing modules
                # inside one branch; cross-branch synthesis is informational only,
                # while compression_gain, human_anchor_distance, and trivial_identity
                # remain strictly enforced.
                cross["status"] = "informational"
                cross["scope"] = "refactor_single_branch"
                cross["reason"] = cross_violation.message
                out_of_scope.append(cross_violation.to_dict())
            else:
                cross["status"] = "failed"
                violations.append(cross_violation)
    else:
        cross["reason"] = "require_cross_branch_bridge is disabled by configuration"

    # -- human anchor distance ---------------------------------------------
    anchor: dict[str, Any] = {
        "status": "skipped",
        "anchors": anchor_ids,
        "max_distance": max_distance,
        "distance": None,
        "reason": None,
    }
    if not anchor_ids:
        anchor["reason"] = "no anchored node ids were supplied (pass anchors or --anchor-file)"
    else:
        targets_for_anchor = _target_ids(dag)
        try:
            adjacency = _adjacency(dag)
            anchor["distance"] = (
                _shortest_distance(adjacency, targets_for_anchor, set(anchor_ids))
                if targets_for_anchor
                else None
            )
            anchor_violation = check_human_anchor_distance(dag, max_distance, anchor_ids)
        except RsiError as exc:
            anchor["status"] = "failed"
            anchor["reason"] = str(exc)
            violations.append(
                RsiViolation(
                    rule=RULE_HUMAN_ANCHOR_DISTANCE,
                    message=f"human-anchor distance gate cannot be evaluated: {exc}",
                    remediation="Provide a DAG with a valid target node and genuine dependency edges.",
                    node_id=None,
                )
            )
        else:
            if anchor_violation is None:
                anchor["status"] = "passed"
            else:
                anchor["status"] = "failed"
                violations.append(anchor_violation)

    # -- trivial identities -------------------------------------------------
    trivial_ids = trivial_identities(dag)
    # A short tactic in an already verified import (e.g. "by ring") says
    # nothing about the size of the elaborated proof. Keep the full graph
    # for scoring and all other gates. Never exempt the proposed roots.
    unchanged = set(unchanged_source_dependencies)
    inherited = []
    if dag.get("generator", {}).get("backend") == "source-heuristic":
        roots = {node["id"] for node in dag["nodes"] if node.get("is_root")}
        roots.add(dag.get("target", {}).get("name"))
        inherited = sorted((set(trivial_ids) & unchanged) - roots)
        trivial_ids = sorted(set(trivial_ids) - set(inherited))
    trivial: dict[str, Any] = {
        "unchanged_source_dependencies": inherited,
        "status": "passed",
        "policy": policy,
        "node_ids": trivial_ids,
        "count": len(trivial_ids),
    }
    if policy == "fold":
        trivial["status"] = "folded" if trivial_ids else "passed"
    elif trivial_ids:
        trivial["status"] = "failed"
        violations.append(
            RsiViolation(
                rule=RULE_TRIVIAL_IDENTITY,
                message=(
                    f"{len(trivial_ids)} trivial wrapper declaration(s) detected while "
                    "[rsi].trivial_identity_policy is reject: "
                    + ", ".join(trivial_ids)
                    + f"; each has proof_size <= {TRIVIAL_PROOF_SIZE_MAX} and no "
                    "project-layer dependency"
                ),
                remediation=(
                    "Fold these wrappers into the declarations they forward to (set "
                    "[rsi].trivial_identity_policy = fold), or give them real proof "
                    f"content above {TRIVIAL_PROOF_SIZE_MAX} tokens."
                ),
                node_id=trivial_ids[0] if len(trivial_ids) == 1 else None,
            )
        )

    scoped_rules = {RULE_COMPRESSION_GAIN, RULE_CROSS_BRANCH_BRIDGE, RULE_HUMAN_ANCHOR_DISTANCE}
    if not in_scope:
        # P1-1: an ordinary [Prove-Sorry]/[Formalize]/seed PR only receives
        # informational RSI metrics; it must never be blocked by the scope-bound
        # gates. The violations are preserved in the report for reviewers.
        active: list[RsiViolation] = []
        for violation in violations:
            if violation.rule in scoped_rules:
                out_of_scope.append(violation.to_dict() if hasattr(violation, "to_dict") else {
                    "rule": violation.rule,
                    "message": violation.message,
                    "remediation": violation.remediation,
                    "node_id": violation.node_id,
                })
            else:
                active.append(violation)
        violations = active
        for gate in (compression, cross, anchor):
            if gate.get("status") == "failed":
                gate["status"] = "informational"
                gate["scope"] = "out_of_scope"
        details_scope = {
            "in_scope": False,
            "applies_to_labels": configured_labels,
            "labels": active_labels,
        }
    else:
        details_scope = {
            "in_scope": True,
            "applies_to_labels": configured_labels,
            "labels": active_labels,
            "mode": "refactor_single_branch" if refactor_only else "full",
        }
    details: dict[str, Any] = {
        "target": (dag.get("target") or {}).get("name"),
        "target_ids": effective_targets,
        "project_nodes": len(project_layer(dag)),
        "metric": "ast_statement_ratio",
        "scope": details_scope,
        "informational_violations": out_of_scope,
        "config": {
            "min_compression_gain": min_gain,
            "require_cross_branch_bridge": cross_enabled,
            "max_human_anchor_distance": max_distance,
            "trivial_identity_policy": policy,
            "base_status": base_status,
            "base_dag_supplied": base_dag is not None,
            "applies_to_labels": configured_labels,
        },
        "gates": {
            "compression_gain": compression,
            "cross_branch_bridge": cross,
            "human_anchor_distance": anchor,
            "trivial_identity": trivial,
        },
    }
    return RsiReport(ok=not violations, violations=violations, details=details)


__all__ = [
    "DEFAULT_MAX_HUMAN_ANCHOR_DISTANCE",
    "DEFAULT_MIN_COMPRESSION_GAIN",
    "DEFAULT_TRIVIAL_IDENTITY_POLICY",
    "RsiError",
    "RsiReport",
    "RsiViolation",
    "RULE_COMPRESSION_GAIN",
    "RULE_CROSS_BRANCH_BRIDGE",
    "RULE_HUMAN_ANCHOR_DISTANCE",
    "RULE_TRIVIAL_IDENTITY",
    "TRIVIAL_IDENTITY_POLICIES",
    "TRIVIAL_PROOF_SIZE_MAX",
    "check_compression_gain",
    "check_cross_branch_bridge",
    "ast_statement_ratio",
    "check_human_anchor_distance",
    "compression_metric",
    "evaluate_rsi",
    "node_domain",
    "project_layer",
    "trivial_identities",
]
