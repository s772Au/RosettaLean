"""Contract v1.0 mode `attribution-sync`: refresh attribution artifacts after a merge.

For every changed `.lean` file at HEAD whose paired narrative is `verified`, this
mode:

1. extracts the Proof DAG with `rosettalean_meta.driver.extract_artifacts`
   (backend `auto`, which falls back to the source heuristic when no Lean toolchain
   is installed);
2. attributes the project layer with git blame (`authorship_from_git`) and scores it
   with `rosettalean_meta.scoring.score_dag`;
3. rewrites the pair's frontmatter `contributors` (score-descending) with
   `rosettalean_verifier.frontmatter.render_document`, keeping
   `joint_attribution` as the final key;
4. regenerates the repository-wide `AUTHORS.md` from *all* pairs (scores summed,
   joint attribution as the last section);
5. writes an aggregated `sbom.json` with the infrastructure nodes (module/name/kind)
   of the processed DAGs;
6. writes `attribution-sync.json` for the summary step.

The script never runs git commit or push: CI commits the regenerated artifacts, and
the diff is the audit trail.
"""

from __future__ import annotations

import hashlib
import os
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rosettalean_meta.attribution import authorship_from_git
from rosettalean_meta.dag import canonical_dag_hash, merge_dags
from rosettalean_meta.driver import extract_artifacts
from rosettalean_meta.scoring import AttributionConfig, score_dag
from rosettalean_verifier.diff import parse_diff
from rosettalean_verifier.frontmatter import parse_frontmatter_text, render_document
from rosettalean_verifier.pairs import discover_pairs
from rosettalean_verifier.signature import parse_declarations

from common import (
    ROOT,
    changed_files,
    load_manifest,
    read_diff,
    run_git,
    summary,
    write_json,
)

ZERO_SHA_CHARS = {"0"}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_zero_sha(value: str) -> bool:
    stripped = value.strip()
    return bool(stripped) and set(stripped) <= ZERO_SHA_CHARS


def _diff_range() -> tuple[str, str]:
    """Return (base, head) for the changed-file computation.

    Push events carry `github.event.before`; when it is empty (schedule,
    workflow_dispatch, first push of a branch) fall back to the parent commit and
    finally to the whole tracked tree.
    """
    base = (os.environ.get("BASE_SHA") or "").strip()
    head = (os.environ.get("HEAD_SHA") or "").strip() or "HEAD"
    if base and not _is_zero_sha(base):
        return base, head
    parent = run_git(["rev-parse", "--verify", "HEAD^"])
    if parent.returncode == 0 and parent.stdout.strip():
        return "HEAD^", "HEAD"
    return "", head


def _changed_lean_paths(manifest: Any) -> tuple[list[str], str, str]:
    listed = changed_files()
    base, head = _diff_range()
    candidates: list[str] = []
    if listed:
        candidates = listed
    elif base:
        process = run_git(["diff", "--name-only", "--find-renames", f"{base}...{head}"])
        if process.returncode != 0:
            process = run_git(["diff", "--name-only", "--find-renames", f"{base}..{head}"])
        if process.returncode == 0:
            candidates = [line.strip() for line in process.stdout.splitlines() if line.strip()]
    else:
        tracked = run_git(["ls-files", "*.lean"])
        if tracked.returncode == 0:
            candidates = [line.strip() for line in tracked.stdout.splitlines() if line.strip()]
    normalized = sorted(
        {
            path.replace("\\", "/")
            for path in candidates
            if path.replace("\\", "/").endswith(".lean")
            and path.replace("\\", "/").startswith(manifest.theorems_root + "/")
        }
    )
    return normalized, base, head


def _added_lines(lean_path: str, base: str, head: str) -> set[int]:
    diff_text = read_diff()
    if diff_text:
        patches = parse_diff(diff_text)
        lines: set[int] = set()
        for patch in patches:
            if any(
                touched and touched.replace("\\", "/").strip("/") == lean_path
                for touched in patch.touched_paths
            ):
                lines.update(line for line, _text in patch.added_lines)
        return lines
    if not base:
        return set()
    process = run_git(
        ["diff", "--no-color", "--no-ext-diff", "-U0", f"{base}...{head}", "--", lean_path]
    )
    if process.returncode != 0:
        process = run_git(
            ["diff", "--no-color", "--no-ext-diff", "-U0", f"{base}..{head}", "--", lean_path]
        )
    if process.returncode != 0:
        return set()
    patches = parse_diff(process.stdout)
    return {line for patch in patches for line, _text in patch.added_lines}


def _root_declarations(lean_path: str, lean_source: str, mapping: dict[str, Any], added: set[int]) -> list[str]:
    """Pick the target declaration(s) of a verified pair at HEAD."""
    declarations = parse_declarations(lean_source, include_defs=True)
    if not declarations:
        return []
    overlapping = [
        declaration.name
        for declaration in declarations
        if any(declaration.line <= line <= declaration.end_line for line in added)
    ]
    if overlapping:
        return overlapping
    stem = Path(lean_path).stem
    identity = str(mapping.get("id") or "")
    suffix = identity.split(".")[-1] if identity else ""
    preferred = [
        declaration
        for declaration in declarations
        if declaration.name.split(".")[-1] in {stem, suffix}
    ]
    if preferred:
        return [preferred[0].name]
    theorems = [
        declaration
        for declaration in declarations
        if declaration.kind in ("theorem", "lemma")
    ]
    if theorems:
        return [theorems[0].name]
    return [declarations[0].name]


def _ordered_frontmatter(
    mapping: dict[str, Any],
    contributors: list[dict[str, Any]],
    joint: str,
    body: str,
) -> str:
    updated = dict(mapping)
    updated["contributors"] = contributors
    ordered = {key: value for key, value in updated.items() if key != "joint_attribution"}
    ordered["joint_attribution"] = joint
    return render_document(ordered, body)


def _sync_pair(
    lean_path: str,
    manifest: Any,
    base: str,
    head: str,
    backend: str,
    sandbox: Any | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    doc_path = lean_path[: -len(".lean")] + ".md"
    doc_file = ROOT / doc_path
    entry: dict[str, Any] = {
        "lean_file": lean_path,
        "doc_path": doc_path,
        "status": "verified",
        "ok": False,
        "changed": False,
        "roots": [],
        "backend": "",
        "dag_hash": "",
        "contributors": [],
        "warnings": [],
        "errors": [],
    }
    if not doc_file.is_file():
        entry["status"] = "unpaired"
        entry["skipped"] = True
        entry["warnings"].append(f"no paired narrative at {doc_path}; skipped")
        return entry, None
    doc_text = doc_file.read_text(encoding="utf-8")
    parsed = parse_frontmatter_text(doc_text)
    if not parsed.ok:
        entry["status"] = "invalid"
        entry["skipped"] = True
        entry["warnings"].append(
            f"invalid frontmatter in {doc_path}: {'; '.join(parsed.errors)}; skipped"
        )
        return entry, None
    status = parsed.mapping.get("status")
    if status != "verified":
        entry["status"] = str(status or "unknown")
        entry["skipped"] = True
        entry["warnings"].append(f"{doc_path} is {status!r}, not 'verified'; skipped")
        return entry, None
    lean_file = ROOT / lean_path
    if not lean_file.is_file():
        entry["status"] = "deleted"
        entry["skipped"] = True
        entry["warnings"].append(f"{lean_path} is not present at HEAD (deleted); skipped")
        return entry, None
    lean_source = lean_file.read_text(encoding="utf-8")
    added = _added_lines(lean_path, base, head)
    roots = _root_declarations(lean_path, lean_source, parsed.mapping, added)
    if not roots:
        entry["errors"].append(f"no target declaration found in {lean_path}")
        return entry, None
    entry["roots"] = roots

    dags: list[dict[str, Any]] = []
    backends: list[str] = []
    for root in roots:
        extraction = extract_artifacts(
            root=ROOT,
            lean_file=lean_path,
            lean_name=root,
            backend=backend,
            theorems_root=manifest.theorems_root,
            toolchain=manifest.toolchain,
            sandbox=sandbox,
        )
        dags.append(extraction.dag)
        backends.append(extraction.backend)
        entry["warnings"].extend(extraction.warnings)
    dag = dags[0] if len(dags) == 1 else merge_dags(dags)
    entry["backend"] = ", ".join(sorted(set(backends)))
    entry["dag_hash"] = canonical_dag_hash(dag)

    authorship = authorship_from_git(ROOT, dag, rev="HEAD", theorems_root=manifest.theorems_root)
    entry["warnings"].extend(authorship.warnings)
    if not authorship.by_node:
        entry["errors"].append(
            "git blame produced no authorship for the project layer; attribution-sync needs a"
            " full history checkout (fetch-depth: 0)"
        )
        return entry, None

    config = AttributionConfig.from_manifest(manifest)
    attribution = score_dag(
        dag,
        authorship.by_node,
        joint_attribution=manifest.joint_attribution,
        config=config,
    )
    contributors = attribution.frontmatter_contributors(config.round_decimals)
    if not contributors:
        entry["errors"].append("the attribution engine produced no contributor")
        return entry, None
    entry["contributors"] = [str(item.get("name")) for item in contributors]
    entry["joint_attribution"] = manifest.joint_attribution

    new_text = _ordered_frontmatter(
        parsed.mapping, contributors, manifest.joint_attribution, parsed.body
    )
    entry["changed"] = new_text != doc_text
    doc_file.write_text(new_text, encoding="utf-8")
    entry["ok"] = True
    return entry, dag


def _aggregate_authors(manifest: Any) -> tuple[list[dict[str, Any]], list[str]]:
    entries: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for pair in discover_pairs(ROOT, manifest.theorems_root):
        doc_file = ROOT / pair.doc_path
        if not doc_file.is_file():
            continue
        parsed = parse_frontmatter_text(doc_file.read_text(encoding="utf-8"))
        if not parsed.ok:
            warnings.append(f"skipped {pair.doc_path}: invalid frontmatter")
            continue
        for item in parsed.mapping.get("contributors") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            handle = item.get("handle") if isinstance(item.get("handle"), str) else None
            key = (handle or name).casefold()
            record = entries.setdefault(
                key,
                {"name": name, "handle": handle, "score": 0.0, "pairs": 0},
            )
            try:
                record["score"] += float(item.get("score") or 0.0)
            except (TypeError, ValueError):
                warnings.append(f"non-numeric contributor score in {pair.doc_path}")
                continue
            record["pairs"] += 1
            if handle and not record["handle"]:
                record["handle"] = handle
            if not record["name"]:
                record["name"] = name
    ordered = sorted(
        entries.values(),
        key=lambda row: (-row["score"], row["name"].casefold(), (row["handle"] or "").casefold()),
    )
    for row in ordered:
        row["score"] = round(float(row["score"]), 2)
    return ordered, warnings


AUTHORS_START = "<!-- rosettalean:authors:start -->"
AUTHORS_END = "<!-- rosettalean:authors:end -->"
TRAJECTORY_INDEX_START = "# rosettalean:index:start"
TRAJECTORY_INDEX_END = "# rosettalean:index:end"


def _render_authors_block(rows: list[dict[str, Any]], joint: str) -> str:
    """The generated five-column table used by OpenPolyMath/AUTHORS.md.

    The 5-column shape (Rank | Contributor | Role / Identity | Cumulative Score |
    Verified Theorems) is part of the downstream repository contract; rewriting it
    to three columns would silently drop historical columns.
    """
    lines = [
        "| Rank | Contributor | Role / Identity | Cumulative Score | Verified Theorems |",
        "| ---: | --- | --- | ---: | ---: |",
    ]
    if rows:
        for index, row in enumerate(rows, start=1):
            name = f"**{row['name']}**"
            identity = f"@{row['handle']}" if row.get("handle") else "Contributor"
            theorems = int(row.get("pairs") or 0)
            lines.append(
                f"| {index} | {name} | {identity} | {row['score']:.2f} | {theorems} |"
            )
    else:
        lines.append("| 1 | _No attributed contributor yet_ | - | 0.00 | 0 |")
    lines += [
        "",
        "_Infrastructure (Mathlib/external) material is exported in the SBOM and never attributed._",
        "",
        f"**{joint}**",
    ]
    return "\n".join(lines).rstrip() + "\n"


def _write_authors(rows: list[dict[str, Any]], joint: str) -> Path:
    """Update AUTHORS.md only inside the anchors; never overwrite policy prose."""
    path = ROOT / "AUTHORS.md"
    block = _render_authors_block(rows, joint)
    if path.is_file():
        text = path.read_text(encoding="utf-8")
        if AUTHORS_START in text and AUTHORS_END in text:
            start = text.index(AUTHORS_START) + len(AUTHORS_START)
            end = text.index(AUTHORS_END)
            updated = text[:start] + "\n" + block + "\n" + text[end:]
        else:
            # Legacy file without anchors: append an anchored block instead of
            # destroying the human-written header/policy text.
            updated = text.rstrip("\n") + "\n\n" + AUTHORS_START + "\n" + block + AUTHORS_END + "\n"
        path.write_text(updated, encoding="utf-8")
        return path
    document = (
        "# Authors\n\n"
        "Generated by the RosettaLean `attribution-sync` workflow from the paired-file frontmatter.\n"
        "The table between the anchors is a derived artifact; everything outside them is maintained by the project.\n\n"
        f"{AUTHORS_START}\n{block}{AUTHORS_END}\n"
    )
    path.write_text(document, encoding="utf-8")
    return path


def _trajectory_sha256(manifest: Any, lean_path: str) -> tuple[str, str]:
    stem = Path(lean_path).stem
    domain = Path(lean_path).parent.name
    trajectory = ROOT / manifest.trajectory_root / domain / (stem + ".jsonl")
    if not trajectory.is_file():
        return trajectory.relative_to(ROOT).as_posix(), ""
    digest = hashlib.sha256(trajectory.read_bytes()).hexdigest()
    return trajectory.relative_to(ROOT).as_posix(), "sha256:" + digest


def _parse_index_records(text: str) -> list[dict[str, str]]:
    """Parse the simple [[trajectory]] blocks of an existing index.toml."""
    records: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "[[trajectory]]":
            if current:
                records.append(current)
            current = {}
            continue
        if current is None or not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        value = value.strip()
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        current[key.strip()] = value
    if current:
        records.append(current)
    return [record for record in records if record.get("theorem_file") or record.get("id")]


def _verified_lean_files(manifest: Any) -> list[str]:
    """Every paired document currently marked status == verified."""
    verified: list[str] = []
    try:
        pairs = list(discover_pairs(ROOT, manifest.theorems_root))
    except Exception:  # noqa: BLE001 - a malformed pair must not crash the sync
        return []
    for pair in pairs:
        doc_file = ROOT / pair.doc_path
        if not doc_file.is_file():
            continue
        try:
            parsed = parse_frontmatter_text(doc_file.read_text(encoding="utf-8"))
        except OSError:
            continue
        if parsed.ok and str(parsed.mapping.get("status") or "") == "verified":
            verified.append(pair.lean_path)
    return sorted(set(verified))


def _write_trajectory_index(processed: list[dict[str, Any]], manifest: Any, now: str) -> Path | None:
    trajectory_root = ROOT / manifest.trajectory_root
    if not trajectory_root.is_dir():
        return None
    index_path = trajectory_root / "index.toml"
    existing_records: list[dict[str, str]] = []
    if index_path.is_file():
        existing_records = _parse_index_records(index_path.read_text(encoding="utf-8"))
    existing_by_file = {
        str(record.get("theorem_file") or record.get("id")): record
        for record in existing_records
        if record.get("theorem_file") or record.get("id")
    }
    processed_by_file = {str(item["lean_file"]): item for item in processed}
    verified = set(_verified_lean_files(manifest))
    theorem_files = sorted(set(existing_by_file) | set(processed_by_file) | verified)
    records: list[dict[str, str]] = []
    for theorem_file in theorem_files:
        existing = dict(existing_by_file.get(theorem_file) or {})
        item = processed_by_file.get(theorem_file)
        path, digest = _trajectory_sha256(manifest, theorem_file)
        if not digest:
            digest = str(existing.get("sha256") or "")
        record = {
            "theorem_file": theorem_file,
            "path": path,
            "sha256": digest,
            "dag_hash": (
                canonical_dag_hash(item["dag"])
                if item and item.get("dag")
                else str(existing.get("dag_hash") or "")
            ),
            "status": "verified" if theorem_file in verified else str(existing.get("status") or "verified"),
        }
        if existing.get("id"):
            record["id"] = existing["id"]
        records.append(record)
    lines = [
        TRAJECTORY_INDEX_START,
        "# Generated by the RosettaLean attribution-sync workflow; keep the anchors.",
        f'generated_at = "{now}"',
        "",
    ]
    for record in records:
        lines += [
            "[[trajectory]]",
            f'theorem_file = "{record["theorem_file"]}"',
            f'path = "{record["path"]}"',
            f'sha256 = "{record["sha256"]}"',
            f'dag_hash = "{record["dag_hash"]}"',
            f'status = "{record["status"]}"',
            "",
        ]
    block = "\n".join(lines).rstrip() + "\n" + TRAJECTORY_INDEX_END + "\n"
    if index_path.is_file():
        text = index_path.read_text(encoding="utf-8")
        if TRAJECTORY_INDEX_START in text and TRAJECTORY_INDEX_END in text:
            start = text.index(TRAJECTORY_INDEX_START)
            end = text.index(TRAJECTORY_INDEX_END) + len(TRAJECTORY_INDEX_END)
            updated = text[:start] + block + text[end:]
        else:
            updated = text.rstrip("\n") + "\n\n" + block
    else:
        updated = "# RosettaLean trajectory index\n\n" + block
    index_path.write_text(updated, encoding="utf-8")
    return index_path


def _write_papers_sbom(processed: list[dict[str, Any]], manifest: Any, now: str) -> Path | None:
    papers = ROOT / "papers" / "sbom"
    if not papers.is_dir():
        return None
    written = 0
    for item in sorted(processed, key=lambda entry: str(entry["lean_file"])):
        lean_path = str(item["lean_file"])
        stem = Path(lean_path).stem
        domain = Path(lean_path).parent.name
        dag = item.get("dag") or {}
        infrastructure = [str(name) for name in (dag.get("sbom", {}) or {}).get("infrastructure", [])]
        target = papers / f"{domain}__{stem}.toml"
        lines = [
            "# Generated by the RosettaLean attribution-sync workflow.",
            f'generated_at = "{now}"',
            f'theorem_file = "{lean_path}"',
            f'dag_hash = "{canonical_dag_hash(dag) if dag else ""}"',
            f'joint_attribution = "{manifest.joint_attribution}"',
            "",
            "[infrastructure]",
        ]
        for name in infrastructure:
            lines.append(f'"{name}" = true')
        lines += ["", f"infrastructure_count = {len(infrastructure)}", ""]
        target.write_text("\n".join(lines), encoding="utf-8")
        written += 1
    return papers if written else None


def _build_sbom(processed: list[dict[str, Any]], backends: list[str], now: str) -> dict[str, Any]:
    infrastructure: dict[str, dict[str, Any]] = {}
    project: dict[str, dict[str, Any]] = {}
    for item in processed:
        dag = item.get("dag")
        if not dag:
            continue
        lean_file = str(item.get("lean_file") or "")
        nodes = {str(node["id"]): node for node in dag.get("nodes", [])}
        for name in dag.get("sbom", {}).get("infrastructure", []) or []:
            node = nodes.get(name, {})
            record = infrastructure.setdefault(
                name,
                {
                    "name": name,
                    "module": node.get("module"),
                    "kind": node.get("kind") or "unknown",
                    "occurrences": 0,
                    "references": [],
                },
            )
            record["occurrences"] += 1
            if lean_file and lean_file not in record["references"]:
                record["references"].append(lean_file)
        for name in dag.get("sbom", {}).get("project", []) or []:
            node = nodes.get(name, {})
            record = project.setdefault(
                name,
                {
                    "name": name,
                    "module": node.get("module"),
                    "kind": node.get("kind") or "unknown",
                    "source_file": lean_file,
                },
            )
    return {
        "schema_version": "1.0",
        "generated_at": now,
        "source": "attribution-sync",
        "backends": sorted(set(backends)),
        "infrastructure": sorted(infrastructure.values(), key=lambda row: row["name"]),
        "project": sorted(project.values(), key=lambda row: row["name"]),
        "totals": {
            "pairs": len(processed),
            "infrastructure": len(infrastructure),
            "project": len(project),
        },
    }


def _finish(report: dict[str, Any]) -> int:
    report["ok"] = report.get("ok") and not report.get("errors")
    path = write_json("attribution-sync.json", report)
    lines = [
        "### RosettaLean attribution sync",
        "",
        f"* workflow: {report.get('workflow') or 'attribution-sync'}",
        f"* base..head: {report.get('base_sha') or '(none)'}..{report.get('head_sha') or 'HEAD'}",
        f"* changed Lean files checked: {report.get('checked')}",
        f"* verified pairs synced: {report.get('synced')}",
        f"* aggregated authors: {len(report.get('authors') or [])}",
    ]
    for pair in report.get("pairs") or []:
        state = "synced" if pair.get("ok") else ("skipped" if pair.get("status") != "verified" else "FAILED")
        lines.append(
            f"* {pair.get('lean_file')}: {state}"
            + (f" ({len(pair.get('contributors') or [])} contributor(s))" if pair.get("ok") else "")
        )
    for warning in report.get("warnings") or []:
        lines.append(f"* warning: {warning}")
    for message in report.get("errors") or []:
        lines.append(f"* error: {message}")
    lines.append("")
    lines.append(f"* report: {path}")
    summary("\n".join(lines))
    for message in report.get("errors") or []:
        print(f"::error::{message}")
    print(
        f"attribution-sync examined {report.get('checked')} changed Lean file(s),"
        f" synced {report.get('synced')} verified pair(s)"
    )
    return 0 if report["ok"] else 1


def main() -> int:
    report: dict[str, Any] = {
        "stage": "attribution_sync",
        "mode": "attribution-sync",
        "workflow": (os.environ.get("WORKFLOW") or "").strip() or "attribution-sync",
        "ok": True,
        "generated_at": utc_now_iso(),
        "base_sha": (os.environ.get("BASE_SHA") or "").strip(),
        "head_sha": (os.environ.get("HEAD_SHA") or "").strip() or "HEAD",
        "changed_paths": [],
        "checked": 0,
        "synced": 0,
        "pairs": [],
        "authors": [],
        "artifacts": {},
        "warnings": [],
        "errors": [],
    }
    try:
        try:
            manifest = load_manifest()
        except SystemExit as exc:
            report["errors"].append(f"cannot load rosettalean.toml: {exc}")
            report["ok"] = False
            return _finish(report)

        backend = (os.environ.get("EXTRACTOR_BACKEND") or "auto").strip().lower() or "auto"
        sandbox = None
        if backend in ("auto", "lean"):
            from rosettalean_verifier.sandbox import DockerSandbox, SandboxConfig

            docker = DockerSandbox(SandboxConfig.from_manifest(manifest))
            if docker.available():
                sandbox = docker
            elif backend == "lean":
                report["errors"].append(
                    "Lean DAG extraction requires the Docker sandbox; host lake execution is forbidden"
                )
                report["ok"] = False
                return _finish(report)
            else:
                backend = "source"
                report["warnings"].append(
                    "docker sandbox unavailable: using the textual source heuristic"
                )
        changed_lean, base, head = _changed_lean_paths(manifest)
        report["base_sha"] = base
        report["head_sha"] = head
        report["changed_paths"] = changed_lean
        report["checked"] = len(changed_lean)
        now = utc_now_iso()
        processed: list[dict[str, Any]] = []
        for lean_path in changed_lean:
            try:
                entry, dag = _sync_pair(lean_path, manifest, base, head, backend, sandbox)
            except Exception as exc:  # noqa: BLE001 - one bad pair must not hide the others
                entry = {
                    "lean_file": lean_path,
                    "doc_path": lean_path[: -len(".lean")] + ".md",
                    "status": "error",
                    "ok": False,
                    "warnings": [],
                    "errors": [f"{type(exc).__name__}: {exc}"],
                }
                dag = None
            report["pairs"].append(entry)
            report["warnings"].extend(entry.get("warnings") or [])
            report["errors"].extend(entry.get("errors") or [])
            if entry.get("ok"):
                report["synced"] += 1
                if dag is not None:
                    processed.append({"lean_file": lean_path, "dag": dag})
            elif entry.get("skipped"):
                continue
            else:
                report["ok"] = False

        rows, author_warnings = _aggregate_authors(manifest)
        report["warnings"].extend(author_warnings)
        report["authors"] = rows
        authors_path = _write_authors(rows, manifest.joint_attribution)
        report["artifacts"]["authors"] = str(authors_path)

        trajectory_index = _write_trajectory_index(processed, manifest, now)
        if trajectory_index is not None:
            report["artifacts"]["trajectory_index"] = str(trajectory_index)
        papers_sbom = _write_papers_sbom(processed, manifest, now)
        if papers_sbom is not None:
            report["artifacts"]["papers_sbom"] = str(papers_sbom)

        sbom = _build_sbom(processed, [entry.get("backend", "") for entry in report["pairs"]], now)
        sbom_path = write_json("sbom.json", sbom)
        report["artifacts"]["sbom"] = str(sbom_path)
        report["sbom_totals"] = sbom["totals"]

        if report["errors"]:
            report["ok"] = False
        return _finish(report)
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 - any crash is a failed sync
        traceback.print_exc()
        report["errors"].append("attribution_sync.py crashed; failing closed")
        report["ok"] = False
        try:
            return _finish(report)
        except Exception:  # noqa: BLE001
            print("::error::attribution_sync.py crashed and could not write its report")
            return 1


if __name__ == "__main__":
    sys.exit(main())
