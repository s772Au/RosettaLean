"""Canonical construction of a paired `.md` document.

Both the translator (Lean -> NL) and the edge worker write pairs through this
module so that the generated frontmatter is byte-identical no matter which path
produced it. Generator ordering is fixed here rather than left to the caller:
ids, dependency layer split and contributor ordering are derived artifacts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .frontmatter import render_document


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class PairDocument:
    """A complete generated pair narrative."""

    frontmatter: dict[str, Any]
    body: str

    def render(self) -> str:
        return render_document(self.frontmatter, self.body)

    def write(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.render(), encoding="utf-8")
        return target


def dependencies_from_dag(dag: dict[str, Any], *, max_infrastructure: int = 64) -> list[dict[str, Any]]:
    """Derive the frontmatter dependency list from a Proof DAG.

    Project-layer declarations are always listed (they are the attribution
    surface). Infrastructure entries are limited to the *direct* dependencies of
    the roots so the frontmatter does not explode with Mathlib's transitive
    closure; the full SBOM remains available in the DAG artifact.
    """
    nodes = {node["id"]: node for node in dag.get("nodes", [])}
    roots = dag.get("roots", [])
    project = dag.get("sbom", {}).get("project", [])
    infrastructure = dag.get("sbom", {}).get("infrastructure", [])

    direct_infra: list[str] = []
    for root in roots:
        node = nodes.get(root)
        if not node:
            continue
        for dep in node.get("depends_on", []):
            dep_node = nodes.get(dep)
            if dep_node is None or dep_node.get("layer") != "infrastructure":
                continue
            if dep not in direct_infra:
                direct_infra.append(dep)
    entries: list[dict[str, Any]] = []
    for name in project:
        node = nodes.get(name, {})
        entry: dict[str, Any] = {"name": name, "layer": "project"}
        module = node.get("module")
        if module:
            entry["module"] = module
        kind = node.get("kind")
        if kind:
            entry["kind"] = kind if kind in ("theorem", "definition", "inductive", "axiom", "opaque") else "unknown"
        entries.append(entry)
    for name in direct_infra[:max_infrastructure]:
        node = nodes.get(name, {})
        entry = {"name": name, "layer": "infrastructure"}
        module = node.get("module")
        if module:
            entry["module"] = module
        kind = node.get("kind")
        if kind:
            entry["kind"] = kind if kind in ("theorem", "definition", "inductive", "axiom", "opaque") else "unknown"
        entries.append(entry)
    return entries


def contributors_from_scores(
    ordered: list[dict[str, Any]],
    *,
    include_zero: bool = False,
    round_decimals: int = 2,
) -> list[dict[str, Any]]:
    """Normalise attribution output into schema-valid contributor entries."""
    out: list[dict[str, Any]] = []
    for entry in ordered:
        score = float(entry.get("score", 0.0))
        if score <= 0 and not include_zero:
            continue
        item: dict[str, Any] = {"name": str(entry["name"])}
        if entry.get("handle"):
            item["handle"] = str(entry["handle"])
        if entry.get("email"):
            item["email"] = str(entry["email"])
        item["score"] = round(score, round_decimals)
        contributions = entry.get("contributions")
        if contributions:
            item["contributions"] = [
                {"declaration": str(c["declaration"]), "weight": round(float(c["weight"]), round_decimals)}
                for c in contributions
            ]
        out.append(item)
    return out


def build_pair(
    *,
    theorem_id: str,
    lean_file: str,
    status: str,
    source_ref: str,
    dependencies: list[dict[str, Any]],
    contributors: list[dict[str, Any]],
    trajectory_hash: str,
    dag_hash: str = "",
    title: str | None = None,
    domain: str | None = None,
    formal_statement: str | None = None,
    joint_attribution: str | None = None,
    body: str = "",
    now: str | None = None,
    created_at: str | None = None,
) -> PairDocument:
    """Build a schema-valid pair document with a deterministic key order."""
    if status not in ("open_sorry", "verified"):
        raise ValueError(f"invalid status {status!r}")
    if status == "verified" and not trajectory_hash:
        raise ValueError("a verified pair requires a trajectory_hash")
    normalized_lean = lean_file.replace("\\", "/").strip("/")
    if not normalized_lean.endswith(".lean"):
        raise ValueError(f"lean_file must end with .lean, got {lean_file!r}")
    parts = normalized_lean[:-5].split("/")
    if len(parts) < 3:
        raise ValueError(f"paired files must live under <root>/<domain>/<name>.lean, got {lean_file!r}")
    domain = domain or parts[-2]
    date_stamp = now or _utc_now()
    frontmatter: dict[str, Any] = {
        "schema_version": "1.0",
        "id": theorem_id,
    }
    if title:
        frontmatter["title"] = title
    frontmatter["domain"] = domain
    frontmatter["lean_file"] = normalized_lean
    frontmatter["status"] = status
    frontmatter["source_ref"] = source_ref
    if formal_statement:
        frontmatter["formal_statement"] = formal_statement
    frontmatter["dependencies"] = dependencies
    frontmatter["contributors"] = contributors
    if joint_attribution:
        frontmatter["joint_attribution"] = joint_attribution
    frontmatter["trajectory_hash"] = trajectory_hash
    frontmatter["dag_hash"] = dag_hash
    frontmatter["created_at"] = created_at or date_stamp
    frontmatter["updated_at"] = date_stamp
    return PairDocument(frontmatter=frontmatter, body=body)
