"""Stage 1: static policy, statement pinning and paired-document conformance.

No Lean compiler is involved here. This script runs before the toolchain is even
installed, which is the point: hostile patches are rejected before they can
execute anything.
"""

from __future__ import annotations

import json
import os
import sys

from rosettalean_verifier.diff import (
    build_artifact_violations,
    is_build_artifact_path,
    parse_diff,
    protected_file_violations,
)
from rosettalean_verifier.pairs import check_pr, check_repository, open_sorry_lean_paths
from rosettalean_verifier.preflight import check_files, check_patches
from rosettalean_verifier.rules import RuleSet, Violation
from rosettalean_verifier.signature import compare_signatures

from common import (  # noqa: E402  (scripts directory is on sys.path)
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
    run_git,
    summary,
    write_json,
)


def _index_symlink_violations(paths: list[str]) -> list[Violation]:
    """Reject symbolic links recorded in the git index (mode 120000)."""
    if not paths:
        return []
    process = run_git(["ls-files", "-s", "--", *paths])
    violations: list[Violation] = []
    for line in process.stdout.splitlines():
        meta, _, path = line.partition("\t")
        fields = meta.split()
        if len(fields) >= 1 and fields[0] == "120000" and path:
            violations.append(
                Violation(
                    rule="symlink_path",
                    category="path_policy",
                    severity="error",
                    message=f"symbolic link in the git index: {path!r}",
                    remediation="RosettaLean never admits symbolic links; replace it with a regular file.",
                    file=path,
                    line=0,
                    column=0,
                    snippet="mode 120000",
                )
            )
    return violations

STAGES: list[dict] = []


def _stage(name: str, violations: list) -> None:
    STAGES.append(
        {
            "name": name,
            "passed": not violations,
            "violations": [violation.to_dict() for violation in violations],
        }
    )


def main() -> int:
    manifest = load_manifest()
    is_pr_event = is_pr()
    diff_text = read_diff()
    author = pr_author()
    author_is_maintainer = manifest.is_maintainer(author) if author else False

    if is_pr_event:
        patches = parse_diff(diff_text)
        open_sorry = open_sorry_lean_paths(patches, loader=head_loader, manifest=manifest)

        base_rules = manifest.rule_set()

        def rules_for(path: str) -> RuleSet:
            if path not in open_sorry:
                return base_rules
            # Relax exactly one rule for an open_sorry module; downstream
            # [verifier] extras and disabled ids stay in force.
            merged = tuple(dict.fromkeys(base_rules.disabled_rule_ids + ("sorry",)))
            return RuleSet(
                rules=base_rules.rules,
                extra_forbidden_identifiers=base_rules.extra_forbidden_identifiers,
                extra_forbidden_namespaces=base_rules.extra_forbidden_namespaces,
                extra_forbidden_attributes=base_rules.extra_forbidden_attributes,
                extra_forbidden_import_prefixes=base_rules.extra_forbidden_import_prefixes,
                extra_shadowed_names=base_rules.extra_shadowed_names,
                disabled_rule_ids=merged,
            )

        preflight = check_patches(patches, rule_set_for_path=rules_for, head_loader=head_loader)
        _stage("preflight", preflight.violations)

        path_violations = protected_file_violations(
            patches,
            manifest.protected_files,
            author_is_maintainer=author_is_maintainer,
        )
        touched = sorted(
            {path for patch in patches for path in patch.touched_paths} | set(changed_files())
        )
        path_violations.extend(_index_symlink_violations(touched))
        for candidate in touched:
            if is_build_artifact_path(candidate):
                path_violations.append(
                    Violation(
                        rule="build_artifact_path",
                        category="path_policy",
                        severity="error",
                        message=f"pull request touches generated build output or .lake path {candidate!r}",
                        remediation="Build artifacts are never admitted, regardless of protected_files.",
                        file=candidate,
                        line=0,
                        column=0,
                        snippet=candidate,
                    )
                )
        _stage("path_policy", path_violations)

        pinning_violations = []
        base_sha = os.environ.get("BASE_SHA", "")
        for patch in patches:
            if not patch.touched_paths:
                continue
            if not any((path or "").endswith(".lean") for path in patch.touched_paths):
                continue
            if patch.status == "added":
                continue
            old_path = patch.old_path
            new_path = patch.new_path
            base_source = base_loader(old_path) if old_path else None
            head_source = head_loader(new_path) if new_path else None
            if not base_source and not head_source:
                continue
            pinning_violations.extend(
                compare_signatures(
                    base_source or "",
                    head_source or "",
                    file=new_path or old_path or "<unknown>",
                )
            )
        _stage("signature_pinning", pinning_violations)

        pairs = check_pr(
            patches,
            loader=head_loader,
            manifest=manifest,
            base_loader=base_loader if base_sha else None,
        )
        _stage("pair_conformance", pairs.violations)
    else:
        # Not a PR event: still validate the manifest and the whole tree.
        _stage("manifest", [])
        lean_files = []
        for path in changed_files():
            if path.endswith(".lean"):
                text = head_loader(path)
                if text is not None:
                    lean_files.append((path, text))
        base_rules = manifest.rule_set()

        def repo_rules(path: str) -> RuleSet:
            doc = path[: -len(".lean")] + ".md"
            text = head_loader(doc)
            if text:
                from rosettalean_verifier.frontmatter import parse_frontmatter_text

                parsed = parse_frontmatter_text(text)
                if parsed.ok and parsed.mapping.get("status") == "open_sorry":
                    merged = tuple(dict.fromkeys(base_rules.disabled_rule_ids + ("sorry",)))
                    return RuleSet(
                        rules=base_rules.rules,
                        extra_forbidden_identifiers=base_rules.extra_forbidden_identifiers,
                        extra_forbidden_namespaces=base_rules.extra_forbidden_namespaces,
                        extra_forbidden_attributes=base_rules.extra_forbidden_attributes,
                        extra_forbidden_import_prefixes=base_rules.extra_forbidden_import_prefixes,
                        extra_shadowed_names=base_rules.extra_shadowed_names,
                        disabled_rule_ids=merged,
                    )
            return base_rules

        preflight = check_files(lean_files, rule_set_for_path=repo_rules)
        _stage("preflight", preflight.violations)
        pairs = check_repository(ROOT, manifest)
        _stage("pair_conformance", pairs.violations)

    violations = [violation for stage in STAGES for violation in stage["violations"]]
    report = {
        "stage": "static_admission",
        "ok": not violations,
        "pr": is_pr_event,
        "author": author,
        "author_is_maintainer": author_is_maintainer,
        "stages": STAGES,
        "violations": violations,
    }
    path = write_json("static-admission.json", report)
    emit("static_admission", str(path))

    for violation in violations:
        annotation(violation)

    lines = ["### RosettaLean static admission", "", f"* pull request: {is_pr_event}", f"* author: {author or '(none)'}"]
    for stage in STAGES:
        mark = "PASS" if stage["passed"] else "FAIL"
        lines.append(f"* {stage['name']}: {mark} ({len(stage['violations'])} violation(s))")
    summary("\n".join(lines))

    if violations:
        print(f"static admission rejected the change: {len(violations)} violation(s)")
        return 1
    print("static admission passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
