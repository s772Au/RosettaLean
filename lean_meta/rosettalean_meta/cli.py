"""rosettalean-meta: Proof DAG extraction, SBOM, attribution scoring and previews.

Exit codes: 0 success, 1 tooling error, 2 invalid artifact or rejected input.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .attribution import Authorship, authorship_from_authors, authorship_from_git
from .dag import canonical_dag_hash, dag_summary, load_dag, validate_dag
from .driver import LeanMetaError, LeanMetaUnavailable, extract_artifacts, lean_available
from .report import render_contributor_block, render_pr_preview
from .rsi import (
    DEFAULT_MAX_HUMAN_ANCHOR_DISTANCE,
    DEFAULT_MIN_COMPRESSION_GAIN,
    DEFAULT_TRIVIAL_IDENTITY_POLICY,
    RsiReport,
    evaluate_rsi,
)
from .scoring import AttributionConfig, score_dag


def _load_external_symbols(path: str | None) -> dict[str, dict]:
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return {str(entry["name"]): dict(entry) for entry in data if isinstance(entry, dict) and entry.get("name")}
    if isinstance(data, dict):
        return {str(key): dict(value) if isinstance(value, dict) else {} for key, value in data.items()}
    raise ValueError(f"unsupported external symbol table format in {path}")


def _config_from(path: str | None) -> tuple[AttributionConfig, str, str]:
    if not path:
        return AttributionConfig(), "", ""
    from rosettalean_verifier.manifest import Manifest

    manifest = Manifest.load(path)
    return AttributionConfig.from_manifest(manifest), manifest.joint_attribution, manifest.project_name


def cmd_extract(args) -> int:
    root = Path(args.root)
    lean_file = args.file.replace("\\", "/").strip("/")
    try:
        result = extract_artifacts(
            root=root,
            lean_file=lean_file,
            lean_name=args.name,
            backend=args.backend,
            theorems_root=args.theorems_root,
            external_symbols=_load_external_symbols(args.external_index),
            toolchain=args.toolchain,
        )
    except (LeanMetaUnavailable, LeanMetaError, ValueError) as exc:
        print(f"extraction failed: {exc}", file=sys.stderr)
        return 1
    dag_path = Path(args.out_dag)
    dag_path.parent.mkdir(parents=True, exist_ok=True)
    dag_path.write_text(json.dumps(result.dag, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tree_path = None
    if result.proof_tree and args.out_tree:
        tree_path = Path(args.out_tree)
        tree_path.parent.mkdir(parents=True, exist_ok=True)
        tree_path.write_text(json.dumps(result.proof_tree, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    payload = {
        "ok": True,
        "backend": result.backend,
        "dag_path": str(dag_path),
        "dag_hash": result.dag_hash,
        "tree_path": str(tree_path) if tree_path else None,
        "warnings": result.warnings,
        "metrics": result.dag.get("metrics", {}),
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"DAG written to {dag_path} ({result.backend}) {result.dag_hash}")
        print(json.dumps(result.dag.get("metrics", {}), indent=2))
        for warning in result.warnings:
            print(f"warning: {warning}", file=sys.stderr)
    return 0


def cmd_validate(args) -> int:
    path = getattr(args, "dag_flag", None) or getattr(args, "dag", None)
    if not path:
        print("validate requires a DAG path (positional or --dag)", file=sys.stderr)
        return 1
    try:
        dag = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read DAG: {exc}", file=sys.stderr)
        return 2
    errors = validate_dag(dag)
    if errors:
        for error in errors:
            print(error)
        return 2
    print(f"DAG valid: {dag.get('metrics', {}).get('node_count', '?')} node(s), {canonical_dag_hash(dag)}")
    return 0


def cmd_score(args) -> int:
    dag = load_dag(args.dag)
    config, joint, _project = _config_from(args.config)
    if args.joint_attribution:
        joint = args.joint_attribution
    if args.authorship_json:
        authorship = Authorship.from_json(args.authorship_json)
    elif args.author_name:
        authors = [
            {
                "declaration": node["id"],
                "name": args.author_name,
                "email": args.author_email or f"{args.author_name}@example.invalid",
                "handle": args.author_handle,
                "share": 1.0,
            }
            for node in dag.get("nodes", [])
            if node.get("layer") == "project"
        ]
        authorship = authorship_from_authors(dag, authors)
    else:
        authors_file = args.authors_file
        if authors_file:
            authorship = authorship_from_authors(dag, json.loads(Path(authors_file).read_text(encoding="utf-8")))
        else:
            authorship = authorship_from_git(
                args.root,
                dag,
                rev=args.rev,
                theorems_root=args.theorems_root,
            )
    try:
        result = score_dag(dag, authorship.by_node, joint_attribution=joint, config=config)
    except ValueError as exc:
        print(f"scoring failed: {exc}", file=sys.stderr)
        return 1
    payload = {
        "dag_hash": canonical_dag_hash(dag),
        "authorship_rev": authorship.rev,
        "warnings": authorship.warnings,
        "attribution": result.to_dict(),
        "contributor_block": render_contributor_block(
            result, include_joint=config.include_joint_attribution
        ),
    }
    if args.frontmatter_out:
        path = Path(args.frontmatter_out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(result.frontmatter_contributors(config.round_decimals), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(render_contributor_block(result, include_joint=config.include_joint_attribution))
        for warning in authorship.warnings:
            print(f"warning: {warning}", file=sys.stderr)
    return 0


def cmd_preview(args) -> int:
    head_attr = json.loads(Path(args.head).read_text(encoding="utf-8"))
    base_attr = json.loads(Path(args.base).read_text(encoding="utf-8")) if args.base else None
    head_dag = load_dag(args.head_dag) if args.head_dag else None
    base_dag = load_dag(args.base_dag) if args.base_dag else None
    from .scoring import AttributionResult

    def to_result(raw: dict) -> AttributionResult:
        payload = raw.get("attribution", raw)
        from .scoring import Contributor

        contributors = [
            Contributor(
                name=str(entry.get("name", "unknown")),
                handle=entry.get("handle"),
                email=entry.get("email"),
                score=float(entry.get("score", 0)),
                contributions=list(entry.get("contributions", [])),
            )
            for entry in payload.get("contributors", [])
        ]
        return AttributionResult(
            contributors=contributors,
            joint_attribution=str(payload.get("joint_attribution", "")),
            nodes_scored=int(payload.get("nodes_scored", 0)),
        )

    markdown = render_pr_preview(
        head=to_result(head_attr),
        base=base_attr,
        head_dag=head_dag,
        base_dag=base_dag,
    )
    if args.out:
        Path(args.out).write_text(markdown, encoding="utf-8")
        print(f"preview written to {args.out}")
    else:
        print(markdown)
    return 0


def cmd_sbom(args) -> int:
    dag = load_dag(args.dag)
    sbom = dag.get("sbom", {})
    if args.json:
        print(json.dumps(sbom, indent=2))
    else:
        print(f"project-layer declarations ({len(sbom.get('project', []))}):")
        for name in sbom.get("project", []):
            print(f"  {name}")
        print(f"infrastructure declarations ({len(sbom.get('infrastructure', []))}):")
        for name in sbom.get("infrastructure", []):
            print(f"  {name}")
    return 0


def cmd_info(args) -> int:
    dag = load_dag(args.dag)
    print(json.dumps(dag_summary(dag), indent=2))
    return 0


_GATE_STATUS_LABELS = {
    "passed": "PASS",
    "failed": "FAIL",
    "skipped": "SKIP",
    "disabled": "OFF",
    "folded": "FOLD",
}


def _load_anchor_ids(path: str, dag: dict) -> list[str]:
    """Resolve a JSON array of node ids or names against the DAG's nodes."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("anchor file must contain a JSON array of node ids or names")
    nodes = dag.get("nodes", [])
    node_ids = {str(node.get("id")) for node in nodes}
    short_names: dict[str, list[str]] = {}
    for node in nodes:
        short = node.get("short")
        if isinstance(short, str) and short:
            short_names.setdefault(short, []).append(str(node.get("id")))
    resolved: set[str] = set()
    unknown: list[str] = []
    ambiguous: list[str] = []
    for entry in data:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError("anchor file entries must be non-empty strings")
        token = entry.strip()
        if token in node_ids:
            resolved.add(token)
            continue
        matches = short_names.get(token, [])
        if len(matches) == 1:
            resolved.add(matches[0])
            continue
        if len(matches) > 1:
            ambiguous.append(token)
            continue
        suffix_matches = [node_id for node_id in node_ids if node_id.endswith("." + token)]
        if len(suffix_matches) == 1:
            resolved.add(suffix_matches[0])
            continue
        if len(suffix_matches) > 1:
            ambiguous.append(token)
            continue
        unknown.append(token)
    if ambiguous:
        raise ValueError("ambiguous anchor name(s), use the full node id: " + ", ".join(sorted(ambiguous)))
    if unknown:
        raise ValueError("anchor(s) not found in DAG nodes: " + ", ".join(sorted(unknown)))
    return sorted(resolved)


def _rsi_settings(path: str | None) -> dict:
    """Defaults for the [rsi] gates, optionally overridden by a manifest."""
    settings: dict = {
        "min_compression_gain": DEFAULT_MIN_COMPRESSION_GAIN,
        "require_cross_branch_bridge": True,
        "max_human_anchor_distance": DEFAULT_MAX_HUMAN_ANCHOR_DISTANCE,
        "trivial_identity_policy": DEFAULT_TRIVIAL_IDENTITY_POLICY,
    }
    if not path:
        return settings
    from rosettalean_verifier.manifest import Manifest

    manifest = Manifest.load(path)
    settings.update(
        {
            "min_compression_gain": manifest.min_compression_gain,
            "require_cross_branch_bridge": manifest.require_cross_branch_bridge,
            "max_human_anchor_distance": manifest.max_human_anchor_distance,
            "trivial_identity_policy": manifest.trivial_identity_policy,
        }
    )
    return settings


def _fmt_number(value) -> str:
    return "n/a" if value is None else f"{float(value):.4f}"


def _render_rsi_report(report: RsiReport) -> str:
    """Readable block for the [rsi] gates; the JSON form is the machine artifact."""
    details = report.details
    gates = details.get("gates", {})
    config = details.get("config", {})
    target = details.get("target") or "<unknown>"
    lines = [
        f"RSI gates for {target}",
        f"  project declarations: {details.get('project_nodes', 0)}",
        "  config: "
        f"min_compression_gain={config.get('min_compression_gain')} "
        f"require_cross_branch_bridge={config.get('require_cross_branch_bridge')} "
        f"max_human_anchor_distance={config.get('max_human_anchor_distance')} "
        f"trivial_identity_policy={config.get('trivial_identity_policy')}",
        "",
    ]

    compression = gates.get("compression_gain", {})
    status = str(compression.get("status", "unknown"))
    if status == "skipped":
        compression_text = f"not enforced: {compression.get('reason')}"
    else:
        compression_text = (
            f"base {_fmt_number(compression.get('base_metric'))} -> "
            f"head {_fmt_number(compression.get('head_metric'))} "
            f"(required {_fmt_number(compression.get('required'))})"
        )
        if compression.get("gain_unbounded"):
            compression_text += ", gain unbounded"
        elif compression.get("gain") is not None:
            compression_text += f", gain {float(compression['gain']):.4f}"
    lines.append(
        f"  {'compression_gain':<22}{_GATE_STATUS_LABELS.get(status, status.upper()):<5}{compression_text}"
    )

    cross = gates.get("cross_branch_bridge", {})
    status = str(cross.get("status", "unknown"))
    if status == "disabled":
        cross_text = "disabled by configuration"
    else:
        domains = cross.get("domains") or []
        cross_text = "domains: " + (", ".join(str(domain) for domain in domains) if domains else "none")
        if status == "failed" and cross.get("reason"):
            cross_text = str(cross["reason"])
    lines.append(
        f"  {'cross_branch_bridge':<22}{_GATE_STATUS_LABELS.get(status, status.upper()):<5}{cross_text}"
    )

    anchor = gates.get("human_anchor_distance", {})
    status = str(anchor.get("status", "unknown"))
    if status == "skipped":
        anchor_text = f"not enforced: {anchor.get('reason')}"
    else:
        distance = anchor.get("distance")
        anchor_text = (
            f"nearest anchor distance {distance if distance is not None else 'unreachable'} "
            f"(max {anchor.get('max_distance')}, "
            f"{len(anchor.get('anchors') or [])} anchor(s) supplied)"
        )
    lines.append(
        f"  {'human_anchor_distance':<22}{_GATE_STATUS_LABELS.get(status, status.upper()):<5}{anchor_text}"
    )

    trivial = gates.get("trivial_identity", {})
    status = str(trivial.get("status", "unknown"))
    ids = [str(node_id) for node_id in trivial.get("node_ids") or []]
    if status == "folded":
        trivial_text = f"folded {len(ids)} trivial declaration(s): {', '.join(ids)}"
    elif status == "failed":
        trivial_text = f"rejected {len(ids)} trivial declaration(s): {', '.join(ids)}"
    else:
        trivial_text = "no trivial wrapper declarations"
    lines.append(
        f"  {'trivial_identity':<22}{_GATE_STATUS_LABELS.get(status, status.upper()):<5}{trivial_text}"
    )

    lines.append("")
    if report.ok:
        lines.append("RESULT: PASS")
    else:
        lines.append(f"RESULT: FAIL ({len(report.violations)} violation(s))")
        for violation in report.violations:
            lines.append(f"  - [{violation.rule}] {violation.message}")
            if violation.node_id:
                lines.append(f"    node: {violation.node_id}")
            lines.append(f"    remediation: {violation.remediation}")
    return "\n".join(lines)


def cmd_rsi(args) -> int:
    try:
        dag = load_dag(args.dag)
    except (OSError, ValueError) as exc:
        print(f"cannot load DAG: {exc}", file=sys.stderr)
        return 2
    base_dag = None
    if args.base_dag:
        try:
            base_dag = load_dag(args.base_dag)
        except (OSError, ValueError) as exc:
            print(f"cannot load base DAG: {exc}", file=sys.stderr)
            return 2
    anchors = None
    if args.anchor_file:
        try:
            anchors = _load_anchor_ids(args.anchor_file, dag)
        except (OSError, ValueError) as exc:
            print(f"cannot load anchor file: {exc}", file=sys.stderr)
            return 2
    try:
        settings = _rsi_settings(args.config)
    except ValueError as exc:
        print(f"cannot load manifest: {exc}", file=sys.stderr)
        return 1
    min_gain = (
        args.min_compression_gain
        if args.min_compression_gain is not None
        else settings["min_compression_gain"]
    )
    max_distance = (
        args.max_anchor_distance
        if args.max_anchor_distance is not None
        else settings["max_human_anchor_distance"]
    )
    try:
        report = evaluate_rsi(
            dag,
            min_compression_gain=min_gain,
            require_cross_branch_bridge=bool(settings["require_cross_branch_bridge"]),
            max_human_anchor_distance=max_distance,
            trivial_identity_policy=str(settings["trivial_identity_policy"]),
            base_dag=base_dag,
            base_status=args.base_status,
            anchors=anchors,
        )
    except ValueError as exc:
        print(f"rsi evaluation failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(_render_rsi_report(report))
    return 0 if report.ok else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rosettalean-meta",
        description="Proof DAG extraction, SBOM layering, attribution scoring and RSI gates.",
    )
    parser.add_argument("--version", action="version", version="rosettalean-meta 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)

    extract = sub.add_parser("extract", help="extract the Proof DAG for one declaration")
    extract.add_argument("--root", required=True)
    extract.add_argument("--file", required=True, help="repo-relative .lean file")
    extract.add_argument("--name", required=True, help="qualified declaration name")
    extract.add_argument("--backend", default="auto", choices=["auto", "lean", "source"])
    extract.add_argument("--theorems-root", default="theorems")
    extract.add_argument("--external-index", default=None, help="JSONL/JSON symbol table for external modules")
    extract.add_argument("--toolchain", default="")
    extract.add_argument("--out-dag", required=True)
    extract.add_argument("--out-tree", default=None)
    extract.add_argument("--json", action="store_true")

    validate = sub.add_parser("validate", help="validate a DAG artifact")
    validate.add_argument("dag", nargs="?", default=None)
    validate.add_argument("--dag", dest="dag_flag", default=None)

    score = sub.add_parser("score", help="score contributors from the DAG and git history")
    score.add_argument("--dag", required=True)
    score.add_argument("--root", default=".")
    score.add_argument("--rev", default="HEAD")
    score.add_argument("--theorems-root", default="theorems")
    score.add_argument("--config", default=None, help="rosettalean.toml with attribution weights")
    score.add_argument("--joint-attribution", default=None)
    score.add_argument("--authorship-json", default=None)
    score.add_argument("--authors-file", default=None, help="JSON list of {declaration, name, email, share}")
    score.add_argument("--author-name", default=None, help="attribute every declaration to one author")
    score.add_argument("--author-email", default=None)
    score.add_argument("--author-handle", default=None)
    score.add_argument("--frontmatter-out", default=None)
    score.add_argument("--json", action="store_true")

    preview = sub.add_parser("preview", help="render the attribution preview comment")
    preview.add_argument("--head", required=True)
    preview.add_argument("--base", default=None)
    preview.add_argument("--head-dag", default=None)
    preview.add_argument("--base-dag", default=None)
    preview.add_argument("--out", default=None)

    sbom = sub.add_parser("sbom", help="print the infrastructure/project SBOM split")
    sbom.add_argument("--dag", required=True)
    sbom.add_argument("--json", action="store_true")

    info = sub.add_parser("info", help="print a DAG summary")
    info.add_argument("--dag", required=True)

    rsi = sub.add_parser("rsi", help="evaluate the [rsi] refactor/synthesis integrity gates")
    rsi.add_argument("--dag", required=True)
    rsi.add_argument(
        "--base-dag",
        default=None,
        help="DAG of the base artifact (enables the compression gate)",
    )
    rsi.add_argument(
        "--base-status",
        default=None,
        help="base artifact status; compression gain is enforced only when this is 'verified'",
    )
    rsi.add_argument(
        "--anchor-file",
        default=None,
        help="JSON array of literature-anchored node ids or names",
    )
    rsi.add_argument("--config", default=None, help="rosettalean.toml supplying [rsi] defaults")
    rsi.add_argument(
        "--min-compression-gain",
        type=float,
        default=None,
        help="override [rsi].min_compression_gain",
    )
    rsi.add_argument(
        "--max-anchor-distance",
        type=int,
        default=None,
        help="override [rsi].max_human_anchor_distance",
    )
    rsi.add_argument("--json", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "extract": cmd_extract,
        "validate": cmd_validate,
        "score": cmd_score,
        "preview": cmd_preview,
        "sbom": cmd_sbom,
        "info": cmd_info,
        "rsi": cmd_rsi,
    }
    return handlers[args.command](args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
