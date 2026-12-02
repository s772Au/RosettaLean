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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rosettalean-meta",
        description="Proof DAG extraction, SBOM layering and attribution scoring.",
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
    }
    return handlers[args.command](args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
