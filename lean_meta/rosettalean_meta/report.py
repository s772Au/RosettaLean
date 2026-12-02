"""Human-facing attribution reports: contributor blocks and PR preview comments.

Everything here is pure formatting of machine artifacts, so the same text appears
in the paired Markdown, the PR preview comment and the CLI output.
"""

from __future__ import annotations

from typing import Any

from .scoring import AttributionResult

MAX_ROWS = 40
BT = chr(96)


def _code(text: Any) -> str:
    return BT + str(text) + BT


def _score_of(entry: dict[str, Any]) -> float:
    try:
        return float(entry.get("score", 0.0))
    except (TypeError, ValueError):
        return 0.0


def _name_of(entry: dict[str, Any]) -> str:
    return str(entry.get("name") or entry.get("handle") or entry.get("email") or "unknown")


def render_contributor_block(result: AttributionResult, *, include_joint: bool = True) -> str:
    """Canonical contributor block appended to paired Markdown."""
    lines: list[str] = ["## Contributors", ""]
    for index, contributor in enumerate(result.contributors, start=1):
        handle = f" (@{contributor.handle})" if contributor.handle else ""
        lines.append(f"{index}. **{contributor.name}**{handle} -- {contributor.score:.2f}")
    if not result.contributors:
        lines.append("_No contributor could be attributed to the project layer of this proof._")
    lines.append("")
    if include_joint and result.joint_attribution:
        lines.append(f"**{result.joint_attribution}**")
    return "\n".join(lines).rstrip() + "\n"


def render_attribution_table(
    base: list[dict[str, Any]],
    head: list[dict[str, Any]],
) -> list[str]:
    """Markdown table of score changes between two attribution snapshots."""
    base_by_id: dict[str, dict[str, Any]] = {}
    for entry in base:
        key = str(entry.get("handle") or entry.get("email") or entry.get("name"))
        base_by_id[key] = entry
    head_by_id: dict[str, dict[str, Any]] = {}
    for entry in head:
        key = str(entry.get("handle") or entry.get("email") or entry.get("name"))
        head_by_id[key] = entry
    keys = sorted(set(base_by_id) | set(head_by_id))
    lines = ["| contributor | base score | head score | delta |", "| --- | ---: | ---: | ---: |"]
    for key in keys[:MAX_ROWS]:
        left = base_by_id.get(key, {})
        right = head_by_id.get(key, {})
        name = _name_of(right) if right else _name_of(left)
        before = _score_of(left)
        after = _score_of(right)
        delta = after - before
        arrow = "+" if delta > 1e-9 else ("-" if delta < -1e-9 else "0")
        lines.append(f"| {name} | {before:.2f} | {after:.2f} | {arrow}{abs(delta):.2f} |")
    if len(keys) > MAX_ROWS:
        lines.append(f"| ... {len(keys) - MAX_ROWS} more | | | |")
    return lines


def render_dag_metrics(dag: dict[str, Any]) -> list[str]:
    metrics = dag.get("metrics", {})
    generator = dag.get("generator", {})
    lines = [
        f"* generator backend: {generator.get('backend', 'unknown')} v{generator.get('version', '?')}",
        f"* nodes: {metrics.get('node_count', 0)} "
        f"(project {metrics.get('project_count', 0)}, infrastructure {metrics.get('infrastructure_count', 0)})",
        f"* edges: {metrics.get('edge_count', 0)}, max dependency depth: {metrics.get('max_depth', 0)}",
    ]
    return lines


def render_pr_preview(
    *,
    head: AttributionResult,
    base: dict[str, Any] | None = None,
    head_dag: dict[str, Any] | None = None,
    base_dag: dict[str, Any] | None = None,
    title: str = "Attribution preview",
) -> str:
    """Markdown body for the attribution preview comment posted on a PR."""
    lines = [f"## {title}", ""]
    if head_dag is not None:
        target = head_dag.get("target", {}).get("name", "<unknown>")
        lines.append(f"Target declaration: {_code(target)}")
        lines.append("")
        lines.extend(render_dag_metrics(head_dag))
        lines.append("")

    if base is None:
        lines.append("No baseline attribution artifact exists for this module yet; the head scores are new.")
        lines.append("")
        base_contributors: list[dict[str, Any]] = []
    else:
        base_contributors = list(base.get("contributors", []) if isinstance(base, dict) else base)

    head_contributors = head.frontmatter_contributors()
    lines.extend(render_attribution_table(base_contributors, head_contributors))
    lines.append("")

    if head_dag is not None:
        head_project = set(head_dag.get("sbom", {}).get("project", []))
        base_project = set(base_dag.get("sbom", {}).get("project", [])) if base_dag else set()
        added = sorted(head_project - base_project)
        removed = sorted(base_project - head_project)
        if added:
            lines.append("New project-layer declarations:")
            lines.append("")
            for name in added[:MAX_ROWS]:
                lines.append(f"- {_code(name)}")
            lines.append("")
        if removed:
            lines.append("Removed project-layer declarations:")
            lines.append("")
            for name in removed[:MAX_ROWS]:
                lines.append(f"- {_code(name)}")
            lines.append("")

    if head.joint_attribution:
        lines.append(f"_{head.joint_attribution}_")
        lines.append("")
    lines.append(
        "<sub>Generated by RosettaLean. Scores are derived from the Proof DAG and git history; "
        "infrastructure (Mathlib) material is never attributed.</sub>"
    )
    return "\n".join(lines).rstrip() + "\n"


__all__ = [
    "render_attribution_table",
    "render_contributor_block",
    "render_dag_metrics",
    "render_pr_preview",
]
