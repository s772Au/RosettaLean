"""Stage 1: static policy, statement pinning and paired-document conformance.

No Lean compiler is involved here. This script runs before the toolchain is even
installed, which is the point: hostile patches are rejected before they can
execute anything.
"""

from __future__ import annotations

import json
import os
import sys

from rosettalean_verifier.diff import parse_diff, protected_file_violations
from rosettalean_verifier.pairs import check_pr, check_repository
from rosettalean_verifier.preflight import check_files, check_patches
from rosettalean_verifier.signature import compare_signatures

from common import (  # noqa: E402  (scripts directory is on sys.path)
    ROOT,
    annotation,
    changed_files,
    emit,
    head_loader,
    base_loader,
    is_pr,
    load_manifest,
    pr_author,
    read_diff,
    summary,
    write_json,
)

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

    if is_pr_event and diff_text:
        patches = parse_diff(diff_text)

        preflight = check_patches(patches, head_loader=head_loader)
        _stage("preflight", preflight.violations)

        path_violations = protected_file_violations(
            patches,
            manifest.protected_files,
            author_is_maintainer=author_is_maintainer,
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
        preflight = check_files(lean_files)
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
