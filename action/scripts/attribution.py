"""Stage 3: Proof DAG extraction, contributor scoring and the preview comment body.

Extraction prefers the Lean metaprogramming backend and falls back to the
source-heuristic one; the artifact always records which backend produced it. When
git blame is unavailable (shallow mirrors, tarball checkouts) the PR author is used
as the attribution fallback and that is recorded in the report rather than hidden.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from rosettalean_meta.attribution import authorship_from_authors, authorship_from_git
from rosettalean_meta.dag import canonical_dag_hash, merge_dags
from rosettalean_meta.driver import extract_artifacts
from rosettalean_meta.report import render_contributor_block, render_pr_preview
from rosettalean_meta.rsi import RsiError, evaluate_rsi
from rosettalean_meta.scoring import AttributionConfig, score_dag
from rosettalean_meta.source_extract import collect_declarations, extract_dag_from_source
from rosettalean_verifier.diff import parse_diff
from rosettalean_verifier.frontmatter import parse_frontmatter_text
from rosettalean_verifier.sandbox import DockerSandbox, SandboxConfig
from rosettalean_verifier.signature import parse_declarations

from common import (  # noqa: E402
    REPORT_DIR,
    ROOT,
    annotation,
    base_loader,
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


def _module_lean_path(module: str | None) -> str | None:
    """Map a DAG node's module (dot or slash form) to its repository path."""
    text = str(module or "").replace("\\", "/").strip().strip("/")
    if not text:
        return None
    if text.endswith(".lean"):
        return text
    if "/" in text:
        return text + ".lean"
    return text.replace(".", "/") + ".lean"


def _node_module(node: dict, index: dict) -> str | None:
    module = node.get("module")
    if module:
        return str(module)
    local = index.get(str(node.get("id")))
    if local is not None:
        return str(local.module)
    return None


LINKED_ISSUE_RE = re.compile(
    r"(?i)(?:closes|closed|fixes|fixed|resolves|resolved)\s*#(\d+)"
)


def _parse_labels_env(name: str) -> list[str]:
    raw = os.environ.get(name) or ""
    if not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, list):
        return [str(label) for label in parsed if str(label).strip()]
    return [part.strip() for part in raw.replace("\n", ",").split(",") if part.strip()]


def _linked_issue_numbers(body: str) -> list[int]:
    numbers: list[int] = []
    for match in LINKED_ISSUE_RE.finditer(body or ""):
        number = int(match.group(1))
        if number > 0 and number not in numbers:
            numbers.append(number)
    return numbers


def _fetch_issue_labels(numbers: list[int]) -> list[str]:
    """Read-only linked-issue label lookup (external contributors cannot label PRs)."""
    if not numbers:
        return []
    token = os.environ.get("TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    repository = os.environ.get("REPOSITORY") or os.environ.get("GITHUB_REPOSITORY") or ""
    if not token.strip() or "/" not in repository:
        return []
    owner, name = repository.split("/", 1)
    api = os.environ.get("GITHUB_API_URL") or os.environ.get("GITHUB_API") or "https://api.github.com"
    try:
        from rosettalean_worker.config import GitHubConfig
        from rosettalean_worker.github import GitHubClient, GitHubError
    except Exception:  # noqa: BLE001 - worker package absent in a minimal install
        return []
    labels: list[str] = []
    try:
        client = GitHubClient(GitHubConfig(token=token, api=api), retries=1)
        for number in numbers:
            try:
                issue = client.get_issue(owner, name, number)
            except GitHubError as exc:
                print(f"warning: cannot read labels of linked issue #{number}: {exc}", file=sys.stderr)
                continue
            labels.extend(str(label) for label in issue.labels if str(label).strip())
    except Exception as exc:  # noqa: BLE001 - label lookup is advisory, never fatal
        print(f"warning: linked-issue label lookup failed: {exc}", file=sys.stderr)
        return []
    return labels


def _event_labels() -> list[str]:
    """PR/issue labels plus linked-issue labels, used to scope the RSI gates."""
    labels = _parse_labels_env("PR_LABELS") + _parse_labels_env("ISSUE_LABELS")
    body = os.environ.get("PR_BODY") or os.environ.get("ISSUE_BODY") or ""
    linked = _linked_issue_numbers(body)
    if linked:
        labels.extend(_fetch_issue_labels(linked))
    deduped: list[str] = []
    for label in labels:
        text = str(label).strip()
        if text and text.casefold() not in {item.casefold() for item in deduped}:
            deduped.append(text)
    return deduped


def _compute_rsi_anchors(dag: dict, manifest, target_files: list[str], index: dict) -> list[str]:
    """Literature anchors: project ids in *other* paired modules with a source_ref."""
    anchors: list[str] = []
    target_lean = {path.replace("\\", "/").strip("/") for path in target_files}
    for node in dag.get("nodes", []):
        if node.get("layer") != "project":
            continue
        node_id = str(node.get("id"))
        module = _node_module(node, index)
        lean_path = _module_lean_path(module)
        if not lean_path or not lean_path.startswith(manifest.theorems_root + "/"):
            continue
        if lean_path in target_lean:
            continue
        doc_path = lean_path[: -len(".lean")] + ".md"
        text = head_loader(doc_path)
        if not text:
            continue
        parsed = parse_frontmatter_text(text)
        if not parsed.ok:
            continue
        source_ref = parsed.mapping.get("source_ref")
        if isinstance(source_ref, str) and source_ref.strip():
            anchors.append(node_id)
    return anchors


def _chmod_tree_readable(root: Path) -> None:
    """Ensure staged base files/dirs are readable by the UID 1000 sandbox user."""
    try:
        os.chmod(root, 0o755)
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(root):
        for dirname in dirnames:
            try:
                os.chmod(Path(dirpath) / dirname, 0o755)
            except OSError:
                pass
        for filename in filenames:
            try:
                os.chmod(Path(dirpath) / filename, 0o644)
            except OSError:
                pass


def _safe_stage_destination(scratch: Path, relative: str) -> Path:
    norm = relative.replace("\\", "/").lstrip("/")
    if not norm or norm == ".." or norm.startswith("../") or "/../" in norm:
        raise ValueError(f"unsafe relative path in base checkout: {relative!r}")
    scratch_root = scratch.resolve()
    dest = (scratch_root / norm).resolve()
    if dest != scratch_root and scratch_root not in dest.parents:
        raise ValueError(f"path escapes staging directory: {relative!r}")
    return dest


def _export_base_files_from_git(
    scratch: Path,
    base_sha: str,
    paths: list[str],
    theorems_root: str,
) -> bool:
    """Export Lean workspace files at *base_sha* without materializing symlinks."""
    if not base_sha or not paths:
        return False
    listed = subprocess.run(
        ["git", "ls-tree", "-r", "-z", "--full-tree", base_sha, "--", *paths],
        cwd=str(ROOT),
        capture_output=True,
    )
    if listed.returncode != 0:
        return False
    theorems_prefix = theorems_root.strip("/") + "/"
    blobs: list[tuple[str, bytes]] = []
    for entry in listed.stdout.split(b"\0"):
        if not entry:
            continue
        meta, sep, rel_bytes = entry.partition(b"\t")
        if not sep:
            return False
        parts = meta.split(b" ", 2)
        if len(parts) != 3:
            return False
        mode, obj_type, sha = parts
        rel = rel_bytes.decode("utf-8", "surrogateescape").replace("\\", "/").lstrip("/")
        if mode == b"120000":
            raise ValueError(f"base tree contains symbolic link at {rel}")
        if obj_type != b"blob":
            continue
        if rel.startswith(theorems_prefix) and not rel.endswith(".lean"):
            continue
        _safe_stage_destination(scratch, rel)
        blobs.append((rel, sha))
    if not blobs:
        return True
    batch = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=str(ROOT),
        input=b"".join(sha + b"\n" for _, sha in blobs),
        capture_output=True,
    )
    if batch.returncode != 0:
        return False
    data = batch.stdout
    pos = 0
    for rel, _ in blobs:
        nl = data.find(b"\n", pos)
        if nl < 0:
            return False
        header = data[pos:nl].decode("utf-8", "replace").split(" ")
        if len(header) != 3 or header[1] != "blob":
            return False
        size = int(header[2])
        start = nl + 1
        end = start + size
        if end > len(data):
            return False
        dest = _safe_stage_destination(scratch, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data[start:end])
        pos = end + 1 if end < len(data) and data[end : end + 1] == b"\n" else end
    return True


def _stage_base_checkout(
    scratch: Path,
    manifest,
    base_sha: str,
    lean_path: str,
    base_source: str,
) -> None:
    """Populate a clean, symlink-free base workspace directory for DAG extraction."""
    workspace_files = [
        "lean-toolchain",
        "lakefile.toml",
        "lakefile.lean",
        "lake-manifest.json",
        "rosettalean.toml",
        *manifest.registration_files,
    ]
    stage_paths = list(dict.fromkeys([manifest.theorems_root, *workspace_files]))
    exported = _export_base_files_from_git(
        scratch, base_sha, stage_paths, manifest.theorems_root
    )
    if not exported:
        source_root = ROOT / manifest.theorems_root
        if source_root.is_symlink():
            raise ValueError(f"symbolic link at {manifest.theorems_root}")
        if source_root.is_dir():
            for dirpath, dirnames, filenames in os.walk(source_root, followlinks=False):
                for name in dirnames + filenames:
                    candidate = Path(dirpath) / name
                    if candidate.is_symlink():
                        raise ValueError(f"symbolic link at {candidate.relative_to(ROOT)}")
                for filename in filenames:
                    if not filename.endswith(".lean"):
                        continue
                    src = Path(dirpath) / filename
                    rel = src.relative_to(ROOT).as_posix()
                    dest = _safe_stage_destination(scratch, rel)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, dest)
        for rel in list(dict.fromkeys(workspace_files)):
            src = ROOT / rel
            if src.is_symlink():
                raise ValueError(f"symbolic link at {rel}")
            if src.is_file():
                dest = _safe_stage_destination(scratch, rel)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)
    target = _safe_stage_destination(scratch, lean_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(base_source, encoding="utf-8")
    _chmod_tree_readable(scratch)


def _head_extraction_backend(head_report: dict, lean_path: str) -> str:
    module_backends = [
        str(entry["backend"]).strip()
        for entry in head_report.get("modules", [])
        if str(entry.get("file")).replace("\\", "/") == lean_path and entry.get("backend")
    ]
    if "source-heuristic" in module_backends:
        return "source-heuristic"
    backend = str(head_report.get("backend") or "").strip()
    if backend:
        return backend
    return module_backends[0] if module_backends else ""


def _base_dag_for_rsi(
    manifest,
    base_sha: str,
    lean_targets: list[str],
    head_report: dict,
    *,
    backend: str = "source",
    sandbox=None,
):
    """Return (base_status, base_dag) so the compression gate can be evaluated.

    The gate is only meaningful for a verified base pair; it compares the head
    DAG against a DAG extracted from the *base* Lean source (git show), never
    against the head checkout, and uses the same extraction backend as head.
    """
    if not base_sha or not lean_targets or len(lean_targets) != 1:
        return None, None
    lean_path = lean_targets[0]
    doc_path = lean_path[: -len(".lean")] + ".md"
    base_doc = base_loader(doc_path)
    base_status: str | None = None
    if base_doc:
        parsed = parse_frontmatter_text(base_doc)
        if parsed.ok:
            raw_status = parsed.mapping.get("status")
            base_status = str(raw_status) if raw_status else None
    if base_status != "verified":
        return base_status, None
    base_source = base_loader(lean_path)
    if base_source is None:
        return base_status, None

    head_backend = _head_extraction_backend(head_report, lean_path)
    use_lean_sandbox = (
        backend in ("auto", "lean")
        and sandbox is not None
        and head_backend != "source-heuristic"
    )
    if not use_lean_sandbox and head_backend in ("lean-meta-docker", "lean-meta"):
        head_report["warnings"].append(
            f"RSI compression gate skipped: head used {head_backend!r} without an active sandbox for base"
        )
        return base_status, None

    base_decls = parse_declarations(base_source, include_defs=True)
    base_decl_names = {declaration.name for declaration in base_decls}
    head_roots = [
        str(entry["root"])
        for entry in head_report.get("modules", [])
        if str(entry.get("file")).replace("\\", "/") == lean_path and entry.get("root")
    ]
    roots = [root for root in head_roots if root in base_decl_names]
    if not roots:
        roots = [
            declaration.name
            for declaration in base_decls
            if declaration.kind in ("theorem", "lemma")
        ][:1]
    if not roots:
        head_report["warnings"].append(
            "RSI compression gate skipped: no base declaration could be resolved"
        )
        return base_status, None
    scratch = Path(tempfile.mkdtemp(prefix="rosettalean-rsi-base-"))
    try:
        try:
            _stage_base_checkout(scratch, manifest, base_sha, lean_path, base_source)
        except Exception as exc:  # noqa: BLE001 - a staged-checkout error skips the comparison
            head_report["warnings"].append(f"RSI base checkout staging failed: {exc}")
            return base_status, None
        base_dags: list[dict] = []
        for root in roots:
            try:
                if use_lean_sandbox:
                    extraction = extract_artifacts(
                        root=scratch,
                        lean_file=lean_path,
                        lean_name=str(root),
                        backend=backend,
                        theorems_root=manifest.theorems_root,
                        toolchain=manifest.toolchain,
                        sandbox=sandbox,
                        deps_root=ROOT,
                    )
                    if extraction.warnings:
                        head_report["warnings"].extend(extraction.warnings)
                    if extraction.backend == "source-heuristic" or (
                        head_backend and extraction.backend != head_backend
                    ):
                        head_report["warnings"].append(
                            f"RSI compression gate skipped for {root}: base DAG backend "
                            f"{extraction.backend!r} does not match head backend "
                            f"{(head_backend or 'lean-meta-docker')!r}"
                        )
                        return base_status, None
                    base_dags.append(extraction.dag)
                else:
                    base_dags.append(
                        extract_dag_from_source(
                            root=scratch,
                            lean_file=lean_path,
                            lean_name=str(root),
                            theorems_root=manifest.theorems_root,
                            toolchain=manifest.toolchain,
                        )
                    )
            except Exception as exc:  # noqa: BLE001 - a missing base DAG is a skip
                head_report["warnings"].append(
                    f"RSI base DAG extraction failed for {root}: {exc}"
                )
                if use_lean_sandbox:
                    return base_status, None
        if not base_dags:
            return base_status, None
        return base_status, base_dags[0] if len(base_dags) == 1 else merge_dags(base_dags)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _verified_imports(dag: dict, lean_targets: list[str]) -> set[str]:
    """Identify byte-identical verified imports for a source-only preview."""
    if dag.get("generator", {}).get("backend") != "source-heuristic":
        return set()
    verified = {}
    result = set()
    for node in dag["nodes"]:
        if node.get("layer") != "project" or node.get("is_root"):
            continue
        path = _module_lean_path(node.get("module"))
        if not path or path in lean_targets:
            continue
        if path not in verified:
            original = base_loader(path)
            doc = base_loader(path[:-5] + ".md")
            parsed = parse_frontmatter_text(doc) if doc else None
            verified[path] = bool(
                original and original == head_loader(path) and parsed and parsed.ok
                and parsed.mapping.get("status") == "verified"
            )
        if verified[path]:
            result.add(node["id"])
    return result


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
    # P0-1: PR-head Lean code is never executed on the host runner. The Lean
    # backend only runs through the network-disabled DockerSandbox; otherwise we
    # fall back to the (purely textual) source heuristic.
    sandbox = None
    if backend in ("auto", "lean"):
        config = SandboxConfig.from_manifest(manifest)
        image = os.environ.get("IMAGE", "").strip()
        if image:
            config.image = image
        docker = DockerSandbox(config)
        if docker.available():
            sandbox = docker
        elif backend == "lean":
            report["ok"] = False
            report["violations"].append(
                {
                    "rule": "sandbox_unavailable",
                    "message": "Lean DAG extraction requires the Docker sandbox; host lake execution of PR code is forbidden",
                    "remediation": "Build the verifier image or set EXTRACTOR_BACKEND=source explicitly.",
                }
            )
            path = write_json("attribution.json", report)
            emit("attribution", str(path))
            summary("### RosettaLean attribution\n\nFAIL: Docker sandbox unavailable for Lean extraction.")
            print("attribution failed: docker sandbox required for Lean extraction")
            return 1
        else:
            backend = "source"
            report["warnings"].append(
                "docker sandbox unavailable: using the textual source heuristic instead of host Lean execution"
            )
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
                    sandbox=sandbox,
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

    # RSI integrity gates (red-team P1-08). They run on the final head DAG with
    # anchors derived from other literature-anchored paired modules, and compare
    # the compression metric against the base DAG only when the base pair is
    # verified. An unevaluable compression gate is recorded as skipped, never as
    # a failure; an actual gate violation fails the attribution stage.
    try:
        module_index = collect_declarations(ROOT, theorems_root=manifest.theorems_root)
    except Exception as exc:  # noqa: BLE001 - anchor discovery must not crash the stage
        module_index = {}
        report["warnings"].append(f"RSI anchor index unavailable: {exc}")
    anchors = _compute_rsi_anchors(dag, manifest, lean_targets, module_index)
    base_status, base_dag = _base_dag_for_rsi(
        manifest,
        os.environ.get("BASE_SHA", "").strip(),
        lean_targets,
        report,
        backend=backend,
        sandbox=sandbox,
    )
    try:
        rsi_result = evaluate_rsi(
            dag,
            min_compression_gain=manifest.min_compression_gain,
            require_cross_branch_bridge=manifest.require_cross_branch_bridge,
            max_human_anchor_distance=manifest.max_human_anchor_distance,
            trivial_identity_policy=manifest.trivial_identity_policy,
            base_dag=base_dag,
            base_status=base_status,
            anchors=anchors,
            applies_to_labels=manifest.rsi_applies_to_labels,
            labels=_event_labels(),
            unchanged_source_dependencies=_verified_imports(dag, lean_targets),
        )
    except RsiError as exc:
        report["rsi"] = {
            "status": "failed",
            "ok": False,
            "violation_count": 0,
            "violations": [],
            "error": str(exc),
        }
        report["ok"] = False
        report["violations"].append(
            {
                "rule": "rsi_evaluation",
                "category": "rsi",
                "severity": "error",
                "message": f"RSI gates could not be evaluated: {exc}",
                "remediation": "Fix the [rsi] manifest settings or the Proof DAG so the gates can run.",
                "file": lean_targets[0],
                "line": 0,
                "column": 0,
                "snippet": "",
            }
        )
    else:
        payload = rsi_result.to_dict()
        payload["status"] = "passed" if rsi_result.ok else "failed"
        payload["anchors"] = anchors
        payload["base_status"] = base_status
        payload["base_dag_supplied"] = base_dag is not None
        report["rsi"] = payload
        if not rsi_result.ok:
            report["ok"] = False
            for violation in rsi_result.violations:
                item = violation.to_dict()
                item.update(
                    {
                        "category": "rsi",
                        "severity": "error",
                        "file": lean_targets[0],
                        "line": 0,
                        "column": 0,
                        "snippet": "",
                    }
                )
                report["violations"].append(item)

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
        else:
            report["warnings"].append(f"cannot read {doc_path} at head for attribution freshness check")

    for violation in report["violations"]:
        annotation(violation)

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
    rsi = report.get("rsi")
    if isinstance(rsi, dict):
        lines.append(f"* RSI gates: {rsi.get('status')}")
        for violation in rsi.get("violations") or []:
            lines.append(
                f"* RSI violation [{violation.get('rule')}]: {violation.get('message')}"
            )
        lines.append("")
    if report["warnings"]:
        lines.append("Warnings: " + "; ".join(report["warnings"]))
    summary("\n".join(lines))
    print(f"attribution computed for {len(report.get('contributors', []))} contributor(s)")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        write_json("attribution.json", {
            "ok": False, "stage": "attribution",
            "violations": [{"rule": "attribution_error", "message": type(exc).__name__}],
        })
        raise
