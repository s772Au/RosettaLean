"""Paired lean/markdown conformance: both the schema and the semantic rules."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from rosettalean_verifier.diff import parse_diff
from rosettalean_verifier.frontmatter import parse_frontmatter_text
from rosettalean_verifier.manifest import Manifest
from rosettalean_verifier.pairmodel import build_pair
from rosettalean_verifier.pairs import (
    check_document,
    check_pr,
    check_repository,
    discover_pairs,
    doc_path_for_lean,
    validate_frontmatter,
)

from helpers import LEAN_MODULE_PROVED, commit_all, init_git_repo, manifest_text, unified_diff, write_repo

LEAN_PATH = "theorems/number_theory/primes.lean"
DOC_PATH = "theorems/number_theory/primes.md"
THEOREM_ID = "openpolymath.number_theory.primes"


def trajectory_bytes() -> bytes:
    header = {
        "kind": "trajectory_header",
        "schema_version": "1.0",
        "id": THEOREM_ID,
        "created_at": "2026-01-01T00:00:00Z",
        "task": {"type": "nl2lean", "lean_file": LEAN_PATH},
    }
    event = {
        "kind": "event",
        "seq": 0,
        "ts": "2026-01-01T00:00:01Z",
        "event": "verdict",
        "data": {"ok": True},
    }
    return (json.dumps(header) + "\n" + json.dumps(event) + "\n").encode("utf-8")


def make_pair(
    root: Path,
    *,
    status: str = "verified",
    contributors: list[dict] | None = None,
    trajectory_hash: str | None = None,
    write_trajectory: bool = True,
    lean_source: str = LEAN_MODULE_PROVED,
) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    lean_file = root / LEAN_PATH
    lean_file.parent.mkdir(parents=True, exist_ok=True)
    lean_file.write_text(lean_source, encoding="utf-8")
    data = trajectory_bytes()
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    resolved_hash = digest if trajectory_hash is None else trajectory_hash
    if write_trajectory:
        trajectory = root / "trajectories" / "number_theory" / "primes.jsonl"
        trajectory.parent.mkdir(parents=True, exist_ok=True)
        trajectory.write_bytes(data)
    order = [
        {"name": "Ada Lovelace", "handle": "ada", "score": 12.0},
        {"name": "Grace Hopper", "handle": "grace", "score": 6.0},
    ]
    document = build_pair(
        theorem_id=THEOREM_ID,
        lean_file=LEAN_PATH,
        status=status,
        source_ref="Euclid, Elements IX.20",
        dependencies=[],
        contributors=order if contributors is None else contributors,
        trajectory_hash=resolved_hash,
        dag_hash="sha256:" + "a" * 64,
        title="Infinitely many primes",
        joint_attribution="The OpenPolymath Collaboration",
        body="# Infinitely many primes\n\nNarrative body.\n",
    ).render()
    doc_path = root / DOC_PATH
    doc_path.parent.mkdir(parents=True, exist_ok=True)
    doc_path.write_text(document, encoding="utf-8")
    return lean_file, doc_path


@pytest.fixture()
def repo(tmp_path) -> tuple[Path, Manifest]:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    init_git_repo(root)
    make_pair(root)
    commit_all(root, "pair")
    return root, Manifest.load(root / "rosettalean.toml")


def test_valid_repository_pair_passes(repo) -> None:
    root, manifest = repo
    report = check_repository(root, manifest)
    assert report.pairs_checked == 1
    assert report.ok, [violation.render() for violation in report.violations]


def test_missing_doc_is_reported(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    lean_file = root / LEAN_PATH
    lean_file.parent.mkdir(parents=True, exist_ok=True)
    lean_file.write_text(LEAN_MODULE_PROVED, encoding="utf-8")
    manifest = Manifest.load(root / "rosettalean.toml")
    report = check_repository(root, manifest)
    assert [violation.rule for violation in report.violations] == ["pair_missing"]


def test_orphan_doc_is_reported(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    doc = root / DOC_PATH
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("---\nid: x\n---\n", encoding="utf-8")
    manifest = Manifest.load(root / "rosettalean.toml")
    report = check_repository(root, manifest)
    assert [violation.rule for violation in report.violations] == ["pair_orphan_doc"]


def test_invalid_frontmatter_is_reported(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    make_pair(root)
    doc = root / DOC_PATH
    doc.write_text("no frontmatter here\n", encoding="utf-8")
    manifest = Manifest.load(root / "rosettalean.toml")
    report = check_repository(root, manifest)
    assert "frontmatter_invalid" in {violation.rule for violation in report.violations}


def test_schema_violation_is_reported(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    _, doc = make_pair(root)
    text = doc.read_text(encoding="utf-8").replace("status: verified", "status: done")
    doc.write_text(text, encoding="utf-8")
    manifest = Manifest.load(root / "rosettalean.toml")
    report = check_repository(root, manifest)
    assert "frontmatter_schema" in {violation.rule for violation in report.violations}


def test_lean_file_mismatch_is_reported(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    _, doc = make_pair(root)
    text = doc.read_text(encoding="utf-8").replace(LEAN_PATH, "theorems/number_theory/other.lean")
    doc.write_text(text, encoding="utf-8")
    manifest = Manifest.load(root / "rosettalean.toml")
    violations = check_document(
        doc_path=DOC_PATH,
        text=text,
        lean_source=LEAN_MODULE_PROVED,
        manifest=manifest,
    )
    assert "lean_file_mismatch" in {violation.rule for violation in violations}


def test_id_mismatch_is_reported(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    manifest = Manifest.load(root / "rosettalean.toml")
    mapping = {
        "schema_version": "1.0",
        "id": "openpolymath.number_theory.other_theorem",
        "lean_file": LEAN_PATH,
        "status": "open_sorry",
        "source_ref": "ref",
        "dependencies": [],
        "contributors": [{"name": "Ada", "score": 1.0}],
        "trajectory_hash": "",
    }
    rules = {
        violation.rule
        for violation in validate_frontmatter(
            mapping, doc_path=DOC_PATH, expected_lean=LEAN_PATH, manifest=manifest
        )
    }
    assert "id_mismatch" in rules


def test_unsorted_contributors_are_reported(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    manifest = Manifest.load(root / "rosettalean.toml")
    mapping = {
        "schema_version": "1.0",
        "id": THEOREM_ID,
        "lean_file": LEAN_PATH,
        "status": "open_sorry",
        "source_ref": "ref",
        "dependencies": [],
        "contributors": [
            {"name": "Ada", "score": 1.0},
            {"name": "Grace", "score": 9.0},
        ],
        "trajectory_hash": "",
    }
    rules = {
        violation.rule
        for violation in validate_frontmatter(
            mapping, doc_path=DOC_PATH, expected_lean=LEAN_PATH, manifest=manifest
        )
    }
    assert "contributors_unsorted" in rules


def test_verified_without_trajectory_hash_is_reported(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    manifest = Manifest.load(root / "rosettalean.toml")
    mapping = {
        "schema_version": "1.0",
        "id": THEOREM_ID,
        "lean_file": LEAN_PATH,
        "status": "verified",
        "source_ref": "ref",
        "dependencies": [],
        "contributors": [{"name": "Ada", "score": 1.0}],
        "trajectory_hash": "",
    }
    rules = {
        violation.rule
        for violation in validate_frontmatter(
            mapping, doc_path=DOC_PATH, expected_lean=LEAN_PATH, manifest=manifest
        )
    }
    assert "trajectory_hash_missing" in rules


def test_trajectory_hash_mismatch_is_reported(tmp_path) -> None:
    root = tmp_path / "repo"
    make_pair(root, trajectory_hash="sha256:" + "0" * 64)
    write_repo(root, {}, manifest=manifest_text())
    manifest = Manifest.load(root / "rosettalean.toml")
    violations = check_document(
        doc_path=DOC_PATH,
        text=(root / DOC_PATH).read_text(encoding="utf-8"),
        lean_source=LEAN_MODULE_PROVED,
        manifest=manifest,
        root=root,
    )
    assert "trajectory_hash_mismatch" in {violation.rule for violation in violations}


def test_status_contradiction_with_placeholder_is_reported(tmp_path) -> None:
    root = tmp_path / "repo"
    make_pair(root)
    write_repo(root, {}, manifest=manifest_text())
    (root / LEAN_PATH).write_text(
        LEAN_MODULE_PROVED.replace("exact ⟨p, hpn, hp⟩", "sorry"), encoding="utf-8"
    )
    manifest = Manifest.load(root / "rosettalean.toml")
    violations = check_document(
        doc_path=DOC_PATH,
        text=(root / DOC_PATH).read_text(encoding="utf-8"),
        lean_source=(root / LEAN_PATH).read_text(encoding="utf-8"),
        manifest=manifest,
    )
    assert "status_contradiction" in {violation.rule for violation in violations}


def test_pr_missing_paired_update(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    make_pair(root)
    manifest = Manifest.load(root / "rosettalean.toml")
    old_lean = (root / LEAN_PATH).read_text(encoding="utf-8")
    new_lean = old_lean + "\n-- cosmetic edit\n"
    patch = unified_diff(LEAN_PATH, old_lean, new_lean)
    report = check_pr(
        parse_diff(patch),
        loader=lambda path: (root / path).read_text(encoding="utf-8"),
        manifest=manifest,
    )
    assert [violation.rule for violation in report.violations] == ["pair_not_updated"]


def test_pr_orphan_doc_update(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    _, doc = make_pair(root)
    manifest = Manifest.load(root / "rosettalean.toml")
    old_doc = doc.read_text(encoding="utf-8")
    new_doc = old_doc + "\nExtra prose.\n"
    patch = unified_diff(DOC_PATH, old_doc, new_doc)
    report = check_pr(
        parse_diff(patch),
        loader=lambda path: (root / path).read_text(encoding="utf-8"),
        manifest=manifest,
    )
    assert "pair_orphan_update" in {violation.rule for violation in report.violations}


def test_pr_status_downgrade_is_rejected(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    make_pair(root, status="verified")
    manifest = Manifest.load(root / "rosettalean.toml")
    old_doc = (root / DOC_PATH).read_text(encoding="utf-8")
    new_doc = old_doc.replace("status: verified", "status: open_sorry")
    (root / DOC_PATH).write_text(new_doc, encoding="utf-8")
    patch = unified_diff(DOC_PATH, old_doc, new_doc)
    report = check_pr(
        parse_diff(patch),
        loader=lambda path: (root / path).read_text(encoding="utf-8"),
        manifest=manifest,
        base_loader=lambda path: old_doc if path == DOC_PATH else None,
    )
    assert "status_downgrade" in {violation.rule for violation in report.violations}


def test_build_pair_roundtrip(tmp_path) -> None:
    _, doc = make_pair(tmp_path / "repo")
    parsed = parse_frontmatter_text(doc.read_text(encoding="utf-8"))
    assert parsed.ok
    assert parsed.mapping["id"] == THEOREM_ID
    assert parsed.mapping["status"] == "verified"
    assert len(parsed.mapping["contributors"]) == 2
    assert parsed.mapping["contributors"][0]["score"] == 12.0


def test_discover_pairs_and_doc_mapping(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {})
    make_pair(root)
    pairs = discover_pairs(root, "theorems")
    assert [pair.lean_path for pair in pairs] == [LEAN_PATH]
    assert doc_path_for_lean(LEAN_PATH) == DOC_PATH


def test_contributor_tie_order(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    manifest = Manifest.load(root / "rosettalean.toml")
    mapping = {
        "schema_version": "1.0",
        "id": THEOREM_ID,
        "lean_file": LEAN_PATH,
        "status": "open_sorry",
        "source_ref": "ref",
        "dependencies": [],
        "contributors": [
            {"name": "Zoe", "score": 2.0},
            {"name": "Ada", "score": 2.0},
        ],
        "trajectory_hash": "",
    }
    rules = {
        violation.rule
        for violation in validate_frontmatter(
            mapping, doc_path=DOC_PATH, expected_lean=LEAN_PATH, manifest=manifest
        )
    }
    assert "contributors_tie_order" in rules


def _service_source() -> str:
    return (
        "import Mathlib.Data.Nat.Prime.Infinite\n"
        "namespace OpenPolymath.NumberTheory\n"
        "theorem exists_prime_gt (n : Nat) : ∃ p, n < p ∧ p.Prime := by\n"
        "  sorry\n"
        "end OpenPolymath.NumberTheory\n"
    )


def _service_doc(status: str = "open_sorry") -> str:
    return (
        "---\n"
        "schema_version: 1\n"
        "id: openpolymath.number_theory.exists_prime_gt\n"
        "lean_file: theorems/number_theory/primes.lean\n"
        f"status: {status}\n"
        'source_ref: "Euclid, Elements IX.20"\n'
        "dependencies: []\n"
        "contributors:\n"
        '  - name: "Ada"\n'
        "    score: 1.0\n"
        'joint_attribution: "The OpenPolymath Collaboration"\n'
        'trajectory_hash: ""\n'
        "---\n\n# Placeholder\n"
    )


@pytest.mark.parametrize("status", ["open_sorry", "verified"])
def test_open_sorry_pair_allows_sorry_but_verified_does_not(repo_root, status) -> None:
    manifest = Manifest.load(repo_root / "spec" / "rosettalean.example.toml")
    violations = check_document(
        doc_path="theorems/number_theory/primes.md",
        text=_service_doc(status),
        lean_source=_service_source(),
        manifest=manifest,
    )
    sorry_rule = [violation.rule for violation in violations if violation.rule == "sorry"]
    if status == "open_sorry":
        assert sorry_rule == []
    else:
        assert sorry_rule == ["sorry"]
        assert any(violation.rule == "status_contradiction" for violation in violations)


def test_registration_files_may_be_modified_without_being_paired(repo_root, tmp_path) -> None:
    manifest = Manifest.load(repo_root / "spec" / "rosettalean.example.toml")
    diff = (
        "diff --git a/theorems.lean b/theorems.lean\n"
        "--- a/theorems.lean\n"
        "+++ b/theorems.lean\n"
        "@@ -1 +1,2 @@\n"
        " import OpenPolymath.NumberTheory\n"
        "+import OpenPolymath.Algebra\n"
        "diff --git a/OpenPolymath.lean b/OpenPolymath.lean\n"
        "--- a/OpenPolymath.lean\n"
        "+++ b/OpenPolymath.lean\n"
        "@@ -1 +1 @@\n"
        "-import OpenPolymath.NumberTheory\n"
        "+import OpenPolymath.NumberTheory.Basic\n"
    )
    patches = parse_diff(diff)
    report = check_pr(
        patches,
        loader=lambda path: "import OpenPolymath.Algebra\n",
        manifest=manifest,
        base_loader=lambda path: "import OpenPolymath.NumberTheory\n",
    )
    assert [violation.rule for violation in report.violations] == []
    assert report.pairs_checked == 0


def test_check_pr_counts_unique_changed_pairs(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    make_pair(root)
    manifest = Manifest.load(root / "rosettalean.toml")
    old_lean = (root / LEAN_PATH).read_text(encoding="utf-8")
    new_lean = old_lean + "\n-- refactor\n"
    old_doc = (root / DOC_PATH).read_text(encoding="utf-8")
    new_doc = old_doc + "\nRefactored notes.\n"
    (root / LEAN_PATH).write_text(new_lean, encoding="utf-8")
    (root / DOC_PATH).write_text(new_doc, encoding="utf-8")

    single_diff = unified_diff(LEAN_PATH, old_lean, new_lean) + unified_diff(DOC_PATH, old_doc, new_doc)
    single_report = check_pr(
        parse_diff(single_diff),
        loader=lambda path: (root / path).read_text(encoding="utf-8") if (root / path).is_file() else None,
        manifest=manifest,
    )
    assert single_report.ok, [v.render() for v in single_report.violations]
    assert single_report.pairs_checked == 1

    # A second paired module in the same PR increments pairs_checked to 2.
    second_lean_path = "theorems/algebra/ring_id.lean"
    second_doc_path = "theorems/algebra/ring_id.md"
    second_doc = (
        old_doc.replace(THEOREM_ID, "openpolymath.algebra.ring_id")
        .replace(LEAN_PATH, second_lean_path)
        .replace("domain: number_theory", "domain: algebra")
    )
    (root / "theorems" / "algebra").mkdir(parents=True, exist_ok=True)
    (root / second_lean_path).write_text(LEAN_MODULE_PROVED, encoding="utf-8")
    (root / second_doc_path).write_text(second_doc, encoding="utf-8")
    (root / "trajectories" / "algebra").mkdir(parents=True, exist_ok=True)
    (root / "trajectories" / "algebra" / "ring_id.jsonl").write_bytes(trajectory_bytes())
    two_diff = (
        single_diff
        + unified_diff(second_lean_path, "", LEAN_MODULE_PROVED, old_path="/dev/null")
        + unified_diff(second_doc_path, "", second_doc, old_path="/dev/null")
    )
    two_report = check_pr(
        parse_diff(two_diff),
        loader=lambda path: (root / path).read_text(encoding="utf-8") if (root / path).is_file() else None,
        manifest=manifest,
    )
    assert two_report.ok, [v.render() for v in two_report.violations]
    assert two_report.pairs_checked == 2

    # Missing paired doc update or orphan doc update each still count 1 checked pair.
    lean_only_report = check_pr(
        parse_diff(unified_diff(LEAN_PATH, old_lean, new_lean)),
        loader=lambda path: (root / path).read_text(encoding="utf-8") if (root / path).is_file() else None,
        manifest=manifest,
    )
    assert lean_only_report.pairs_checked == 1
    doc_only_report = check_pr(
        parse_diff(unified_diff(DOC_PATH, old_doc, new_doc)),
        loader=lambda path: (root / path).read_text(encoding="utf-8") if (root / path).is_file() else None,
        manifest=manifest,
    )
    assert doc_only_report.pairs_checked == 1


def test_custom_root_and_malformed_layout(repo) -> None:
    root, _ = repo
    (root / "theorems").rename(root / "thms")
    config = root / "rosettalean.toml"
    config.write_text(manifest_text().replace('theorems_root = "theorems"', 'theorems_root = "thms"'), encoding="utf-8")
    manifest = Manifest.load(config)
    md = root / DOC_PATH.replace("theorems/", "thms/")
    md.write_text(md.read_text(encoding="utf-8").replace(LEAN_PATH, LEAN_PATH.replace("theorems/", "thms/")), encoding="utf-8")
    report = check_repository(root, manifest)
    assert report.ok and report.pairs_checked == 1, report.violations
    (root / "thms/flat.lean").write_text(LEAN_MODULE_PROVED, encoding="utf-8")
    assert [v.rule for v in check_repository(root, manifest).violations] == ["pair_layout"]
