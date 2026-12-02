"""Proof DAG model: construction, validation, layering and canonical hashing.

The JSON artifact follows `spec/schemas/dag.schema.json`. Two producers feed it:

* `lean-meta` - the Lean 4 metaprogramming extractor, which sees the real
  `Lean.Environment` `ConstantInfo` values and therefore the true proof-term AST;
* `source-heuristic` - this package's offline extractor, which derives nodes and
  edges from tokenised sources. It exists so that a repository without a Lean
  toolchain still gets a layered SBOM and attribution, and it is labelled as a
  heuristic wherever it is consumed.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

TOOL_VERSION = "0.1.0"
SCHEMA_VERSION = "1.0"

NODE_KINDS = {
    "theorem",
    "definition",
    "inductive",
    "constructor",
    "recursor",
    "axiom",
    "opaque",
    "quot",
    "unknown",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def dag_schema() -> dict[str, Any]:
    from rosettalean_verifier.manifest import schema_path

    path = schema_path().parent / "dag.schema.json"
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def validate_dag(dag: dict[str, Any]) -> list[str]:
    """Validate a DAG artifact against the protocol schema plus semantic checks."""
    from rosettalean_verifier.schema import check_schema, validate

    schema = dag_schema()
    check_schema(schema)
    errors = validate(dag, schema)
    node_ids = {node.get("id") for node in dag.get("nodes", [])}
    for node in dag.get("nodes", []):
        for dep in node.get("depends_on", []) or []:
            if dep not in node_ids:
                errors.append(f"node {node.get('id')!r} depends on unknown node {dep!r}")
    for edge in dag.get("edges", []):
        if edge.get("from") not in node_ids or edge.get("to") not in node_ids:
            errors.append(f"edge references unknown node: {edge}")
    for root in dag.get("roots", []):
        if root not in node_ids:
            errors.append(f"root {root!r} is not a node")
    return errors


def load_dag(path: str | Path) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    errors = validate_dag(data)
    if errors:
        raise ValueError("invalid DAG artifact:\n  " + "\n  ".join(errors))
    return data


def canonical_dag_hash(dag: dict[str, Any]) -> str:
    """sha256 over a canonical JSON rendering (stable across machines)."""
    payload = json.dumps(dag, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _reachable(nodes_by_id: dict[str, dict[str, Any]], roots: Iterable[str]) -> set[str]:
    seen: set[str] = set()
    stack = list(roots)
    while stack:
        current = stack.pop()
        if current in seen or current not in nodes_by_id:
            continue
        seen.add(current)
        for dep in nodes_by_id[current].get("depends_on", []) or []:
            if dep in nodes_by_id:
                stack.append(dep)
    return seen


def finalize_dag(
    dag: dict[str, Any],
    *,
    prune: bool = True,
    local_names: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Compute depth, fanout, layer split and metrics; optionally prune.

    * layer: a node is `project` when it is declared in this repository and is
      listed in *local_names* (or has `declared_in_repo` set); everything else is
      `infrastructure`.
    * depth: shortest edge distance from the roots.
    * fanout: number of *project* nodes that directly depend on the node.
    """
    nodes = list(dag.get("nodes", []))
    nodes_by_id = {str(node["id"]): node for node in nodes}
    roots = list(dag.get("roots") or [dag.get("target", {}).get("name")])
    roots = [root for root in roots if root in nodes_by_id]
    if not roots:
        raise ValueError("DAG has no valid root node")

    local = {str(name) for name in (local_names or [])}
    for node in nodes:
        if local:
            node["layer"] = "project" if str(node["id"]) in local else "infrastructure"
        elif node.get("layer") not in ("project", "infrastructure"):
            node["layer"] = "project" if node.get("declared_in_repo") else "infrastructure"
        node["is_root"] = str(node["id"]) in roots
        node["depends_on"] = [str(dep) for dep in (node.get("depends_on") or []) if str(dep) in nodes_by_id]

    if prune:
        keep = _reachable(nodes_by_id, roots)
        # only project nodes matter for attribution; infrastructure leaves are kept
        # because they are the SBOM material.
        dropped = [node_id for node_id in nodes_by_id if node_id not in keep]
        nodes = [node for node in nodes if node["id"] in keep]
        nodes_by_id = {node["id"]: node for node in nodes}
        if not nodes:
            raise ValueError("DAG became empty after pruning")

    # depth (BFS, shortest path from any root)
    depth = {node_id: 1 << 30 for node_id in nodes_by_id}
    for root in roots:
        depth[root] = 0
    changed = True
    while changed:
        changed = False
        for node in nodes:
            current = depth[node["id"]]
            for dep in node.get("depends_on", []):
                if depth[dep] > current + 1:
                    depth[dep] = current + 1
                    changed = True
    for node in nodes:
        node["depth"] = depth[node["id"]]

    # fanout over project nodes only (infrastructure never earns authorship)
    fanout = {node_id: 0 for node_id in nodes_by_id}
    for node in nodes:
        if node.get("layer") != "project":
            continue
        for dep in node.get("depends_on", []):
            if dep in fanout:
                fanout[dep] += 1
    for node in nodes:
        node["fanout"] = fanout[node["id"]]

    edges = []
    kinds_by_pair: dict[tuple[str, str], str] = {}
    for node in nodes:
        for dep in node.get("depends_on", []):
            kinds_by_pair[(node["id"], dep)] = "value"
    for edge in dag.get("edges", []) or []:
        pair = (str(edge.get("from")), str(edge.get("to")))
        if pair in kinds_by_pair:
            kinds_by_pair[pair] = str(edge.get("kind", "value"))
    for (source, target), kind in sorted(kinds_by_pair.items()):
        edges.append({"from": source, "to": target, "kind": kind})
    dag["edges"] = edges

    project = sorted(node["id"] for node in nodes if node.get("layer") == "project")
    infrastructure = sorted(node["id"] for node in nodes if node.get("layer") == "infrastructure")
    dag["sbom"] = {"infrastructure": infrastructure, "project": project}
    dag["roots"] = roots
    dag["nodes"] = nodes
    max_depth = max((int(node["depth"]) for node in nodes), default=0)
    dag["metrics"] = {
        "node_count": len(nodes),
        "edge_count": len(edges),
        "infrastructure_count": len(infrastructure),
        "project_count": len(project),
        "max_depth": max_depth,
    }
    dag.setdefault("schema_version", SCHEMA_VERSION)
    dag.setdefault("generated_at", utc_now())
    return dag


def build_dag(
    *,
    target_name: str,
    target_kind: str,
    target_statement: str = "",
    source_file: str = "",
    nodes: list[dict[str, Any]],
    backend: str,
    toolchain: str = "",
    roots: list[str] | None = None,
    local_names: Iterable[str] | None = None,
    generated_at: str | None = None,
    statement_hash: str | None = None,
) -> dict[str, Any]:
    """Assemble and finalize a DAG artifact."""
    statement_hash_value = statement_hash
    if statement_hash_value is None and target_statement:
        statement_hash_value = "sha256:" + hashlib.sha256(target_statement.encode("utf-8")).hexdigest()
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "target": {
            "name": target_name,
            "kind": target_kind if target_kind in ("theorem", "lemma", "definition", "example") else "unknown",
            "source_file": source_file,
            "statement": target_statement,
        },
        "generator": {"backend": backend, "version": TOOL_VERSION, "toolchain": toolchain},
        "generated_at": generated_at or utc_now(),
        "nodes": nodes,
        "edges": [],
        "roots": roots or [target_name],
        "sbom": {"infrastructure": [], "project": []},
        "metrics": {
            "node_count": len(nodes),
            "edge_count": 0,
            "infrastructure_count": 0,
            "project_count": 0,
            "max_depth": 0,
        },
    }
    if statement_hash_value:
        payload["target"]["statement_hash"] = statement_hash_value
    return finalize_dag(payload, local_names=local_names)


def node_map(dag: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(node["id"]): node for node in dag.get("nodes", [])}


def project_nodes(dag: dict[str, Any]) -> list[dict[str, Any]]:
    return [node for node in dag.get("nodes", []) if node.get("layer") == "project"]


def merge_dags(dags: list[dict[str, Any]], *, target: str | None = None) -> dict[str, Any]:
    """Union several per-declaration DAGs into one multi-root artifact."""
    if not dags:
        raise ValueError("merge_dags requires at least one DAG")
    nodes: dict[str, dict[str, Any]] = {}
    roots: list[str] = []
    for dag in dags:
        for node in dag.get("nodes", []):
            node_id = str(node["id"])
            existing = nodes.get(node_id)
            if existing is None:
                nodes[node_id] = {**node, "depends_on": [str(dep) for dep in (node.get("depends_on") or [])]}
            else:
                for key in ("statement_size", "proof_size", "expr_size"):
                    existing[key] = max(int(existing.get(key, 0)), int(node.get(key, 0)))
                for dep in node.get("depends_on") or []:
                    if dep not in existing["depends_on"]:
                        existing["depends_on"].append(dep)
        for root in dag.get("roots", []) or [dag.get("target", {}).get("name")]:
            if root and root not in roots:
                roots.append(str(root))
    merged: dict[str, Any] = {
        "schema_version": dags[0].get("schema_version", SCHEMA_VERSION),
        "target": dict(dags[0].get("target", {})),
        "generator": dict(dags[0].get("generator", {})),
        "generated_at": dags[0].get("generated_at", utc_now()),
        "nodes": list(nodes.values()),
        "edges": [],
        "roots": roots,
        "sbom": {"infrastructure": [], "project": []},
        "metrics": {
            "node_count": len(nodes),
            "edge_count": 0,
            "infrastructure_count": 0,
            "project_count": 0,
            "max_depth": 0,
        },
    }
    if target:
        merged["target"]["name"] = target
    local_names = [
        node_id
        for node_id, node in nodes.items()
        if node.get("layer") == "project"
    ]
    return finalize_dag(merged, local_names=local_names)


def dag_summary(dag: dict[str, Any]) -> dict[str, Any]:
    metrics = dag.get("metrics", {})
    return {
        "target": dag.get("target", {}).get("name"),
        "backend": dag.get("generator", {}).get("backend"),
        "root_hash": canonical_dag_hash(dag),
        "metrics": metrics,
        "layer_split": {
            "project": dag.get("sbom", {}).get("project", []),
            "infrastructure_count": metrics.get("infrastructure_count", 0),
        },
    }


__all__ = [
    "SCHEMA_VERSION",
    "TOOL_VERSION",
    "build_dag",
    "canonical_dag_hash",
    "dag_schema",
    "dag_summary",
    "finalize_dag",
    "load_dag",
    "node_map",
    "project_nodes",
    "utc_now",
    "validate_dag",
]
