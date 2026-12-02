"""Stage 3: Proof DAG extraction, contributor scoring and the preview comment body.

Extraction prefers the Lean metaprogramming backend and falls back to the
source-heuristic one; the artifact always records which backend produced it. When
git blame is unavailable (shallow mirrors, tarball checkouts) the PR author is used
as the attribution fallback and that is recorded in the report rather than hidden.
"""

from __future__ import annotations

import json
import os
import sys

from rosettalean_meta.attribution import authorship_from_authors, authorship_from_git
from rosettalean_meta.dag import canonical_dag_hash, merge_dags
from rosettalean_meta.driver import extract_artifacts
from rosettalean_meta.report import render_contributor_block, render_pr_preview
from rosettalean_meta.scoring import AttributionConfig, score_dag
from rosettalean_verifier.diff import parse_diff
from rosettalean_verifier.frontmatter import parse_frontmatter_text
from rosettalean_verifier.signature import parse_declarations

from common import (  # noqa: E402
    REPORT_DIR,
    ROOT,
    annotation,
    changed_files,
    emit,
    head_loader,
    is_pr,
    load_manifest,
    pr_author,
    read_diff,
    summary,
    write_json,
)


def _roots_for_file(path: str, patches, head_source: str) -> list[str]:
    declarations = parse_declarations(head_source, include_defs=True)
    if not declarations:
        return []
    added_lines: set[int] = set()
    for patch in patches:
        for touched in patch.touched_paths:
            if touched and touched.replace("\\", "/").strip("/") == path:
                added_lines.update(line for line, _ in patch.added_lines)
    roots = []
    for decl in declarations:
        start = decl.line
        end = max(start, decl.end_line)
        if added_lines and any(start <= line <= end for line in added_lines):
            roots.append(decl.name)
    if roots:
        return roots
    theorems = [decl.name for decl in declarations if decl.kind in ("theorem", "lemma")]
    return theorems[:1]


def main() -> int:
    manifest = load_manifest()
    author = pr_author() or "unknown"
    diff_text = read_diff()
    patches = parse_diff(diff_text) if diff_text else []
    changed = changed_files() if is_pr() else []
    lean_targets = [
        path for path in changed if path.endswith(".lean") and path.startswith(manifest.theorems_root + "/")
    ]
    report: dict = {
        "stage": "attribution",
        "ok": True,
        "pr": is_pr(),
        "targets": lean_targets,
        "modules": [],
        "warnings": [],
        "violations": [],
    }

    if not lean_targets:
        path = write_json("attribution.json", report)
        emit("attribution", str(path))
        summary("### RosettaLean attribution\n\nSkipped: no changed Lean modules.")
        print("attribution skipped: no changed Lean modules")
        return 0

    backend = os.environ.get("EXTRACTOR_BACKEND", "auto") or "auto"
    dags = []
    for path in lean_targets:
        head_source = head_loader(path)
        if head_source is None:
            report["warnings"].append(f"cannot read {path} at head")
            continue
        roots = _roots_for_file(path, patches, head_source)
        if not roots:
            report["warnings"].append(f"no changed declaration found in {path}")
            continue
        for root in roots:
            try:
                extraction = extract_artifacts(
                    root=ROOT,
                    lean_file=path,
                    lean_name=root,
                    backend=backend,
                    theorems_root=manifest.theorems_root,
                    toolchain=manifest.toolchain,
                )
            except Exception as exc:  # noqa: BLE001 - attribution is advisory
                report["warnings"].append(f"extraction failed for {root}: {exc}")
                continue
            dags.append(extraction.dag)
            report["modules"].append({"file": path, "root": root, "backend": extraction.backend})

    if not dags:
        report["ok"] = True
        report["skipped"] = True
        path = write_json("attribution.json", report)
        emit("attribution", str(path))
        summary("### RosettaLean attribution\n\nNo DAG could be extracted (see warnings).")
        print("attribution skipped: no extractable DAG")
        return 0

    dag = dags[0] if len(dags) == 1 else merge_dags(dags)
    dag_path = write_json("dag.json", dag)
    report["dag_hash"] = canonical_dag_hash(dag)
    report["backend"] = dag.get("generator", {}).get("backend")

    authorship = None
    try:
        authorship = authorship_from_git(ROOT, dag, rev="HEAD", theorems_root=manifest.theorems_root)
    except Exception as exc:  # noqa: BLE001
        report["warnings"].append(f"git blame unavailable: {exc}")
    if authorship is None or not authorship.by_node:
        report["warnings"].append("falling back to PR-author attribution (no usable git blame)")
        entries = []
        for node in dag.get("nodes", []):
            if node.get("layer") != "project":
                continue
            entries.append(
                {
                    "declaration": node["id"],
                    "name": author,
                    "email": f"{author}@users.noreply.github.com",
                    "handle": author,
                    "share": 1.0,
                }
            )
        authorship = authorship_from_authors(dag, entries)

    config = AttributionConfig.from_manifest(manifest)
    attribution = score_dag(
        dag,
        authorship.by_node,
        joint_attribution=manifest.joint_attribution,
        config=config,
    )
    block = render_contributor_block(attribution, include_joint=config.include_joint_attribution)
    (REPORT_DIR / "contributor-block.md").write_text(block, encoding="utf-8")

    base_payload = None
    base_sha = os.environ.get("BASE_SHA", "")
    if base_sha:
        first_path = lean_targets[0]
        doc_path = first_path[: -len(".lean")] + ".md"
        from common import git_show

        base_doc = git_show(base_sha, doc_path)
        if base_doc:
            parsed = parse_frontmatter_text(base_doc)
            if parsed.ok:
                base_payload = {"contributors": parsed.mapping.get("contributors", [])}

    preview = render_pr_preview(
        head=attribution,
        base=base_payload,
        head_dag=dag,
    )
    (REPORT_DIR / "preview.md").write_text(preview, encoding="utf-8")

    report["contributors"] = attribution.frontmatter_contributors()
    report["nodes_scored"] = attribution.nodes_scored
    report["skipped_below_threshold"] = attribution.skipped
    report["unattributed_nodes"] = attribution.unattributed

    verify_fresh = os.environ.get("VERIFY_ATTRIBUTION", "false").strip().lower() == "true"
    if verify_fresh:
        doc_path = lean_targets[0][: -len(".lean")] + ".md"
        head_doc = head_loader(doc_path)
        if head_doc:
            parsed = parse_frontmatter_text(head_doc)
            declared = parsed.mapping.get("contributors", []) if parsed.ok else []
            computed = attribution.frontmatter_contributors(config.round_decimals)
            normalised_declared = [
                (str(item.get("name")), round(float(item.get("score", 0)), config.round_decimals))
                for item in declared
                if isinstance(item, dict)
            ]
            normalised_computed = [
                (str(item.get("name")), round(float(item.get("score", 0)), config.round_decimals))
                for item in computed
                if isinstance(item, dict)
            ]
            if normalised_declared != normalised_computed:
                violation = {
                    "rule": "contributors_out_of_date",
                    "category": "attribution",
                    "severity": "error",
                    "message": "the generated contributor block does not match the attribution engine output",
                    "remediation": "Regenerate the paired narrative (rosettalean-meta score --frontmatter-out).",
                    "file": doc_path,
                    "line": 1,
                    "column": 0,
                    "snippet": "",
                }
                report["violations"].append(violation)
                report["ok"] = False
                annotation(violation)
        else:
            report["warnings"].append(f"cannot read {doc_path} at head for attribution freshness check")

    path = write_json("attribution.json", report)
    emit("attribution", str(path))
    emit("contributor_block", str(REPORT_DIR / "contributor-block.md"))
    emit("dag", str(dag_path))

    lines = [
        "### RosettaLean attribution",
        "",
        f"* Proof DAG backend: {report.get('backend')}",
        f"* nodes scored: {report.get('nodes_scored')}",
        f"* DAG hash: {report.get('dag_hash')}",
        "",
    ]
    if report["warnings"]:
        lines.append("Warnings: " + "; ".join(report["warnings"]))
    summary("\n".join(lines))
    print(f"attribution computed for {len(report.get('contributors', []))} contributor(s)")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
