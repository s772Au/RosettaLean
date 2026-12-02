"""The published protocol artifacts validate against the published schemas."""

from __future__ import annotations

import json

from rosettalean_verifier.frontmatter import parse_frontmatter_text, render_document
from rosettalean_verifier.manifest import Manifest, load_schema, schema_path
from rosettalean_verifier.pairs import frontmatter_schema, validate_frontmatter
from rosettalean_verifier.schema import check_schema, validate
from rosettalean_translator.trajectory import TrajectoryWriter

from helpers import issue_body


def _schema(name: str) -> dict:
    with (schema_path().parent / name).open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    check_schema(data)
    return data


def test_all_bundled_schemas_are_in_the_supported_subset() -> None:
    for name in (
        "rosettalean.schema.json",
        "frontmatter.schema.json",
        "dag.schema.json",
        "trajectory.schema.json",
        "issue-meta.schema.json",
    ):
        schema = _schema(name)
        assert schema["$schema"].startswith("https://json-schema.org/")
        validate({}, schema)  # invalid instances should produce errors, not crashes


def test_manifest_example_matches_schema() -> None:
    manifest = Manifest.load(schema_path().parent.parent / "rosettalean.example.toml")
    assert not validate(manifest.raw, load_schema())


def test_frontmatter_example_is_valid(repo_root) -> None:
    doc = repo_root / "spec" / "examples" / "theorems" / "number_theory" / "infinitude_of_primes.md"
    parsed = parse_frontmatter_text(doc.read_text(encoding="utf-8"))
    assert parsed.ok, parsed.errors
    errors = validate(parsed.mapping, frontmatter_schema())
    assert errors == [], errors
    manifest = Manifest.load(repo_root / "spec" / "rosettalean.example.toml")
    semantic = validate_frontmatter(
        parsed.mapping,
        doc_path="theorems/number_theory/infinitude_of_primes.md",
        expected_lean="theorems/number_theory/infinitude_of_primes.lean",
        manifest=manifest,
    )
    assert semantic == [], [violation.render() for violation in semantic]


def test_dag_example_matches_schema(repo_root) -> None:
    dag = json.loads(
        (repo_root / "spec" / "examples" / "dag" / "number_theory__infinitude_of_primes.json").read_text(encoding="utf-8")
    )
    errors = validate(dag, _schema("dag.schema.json"))
    assert errors == [], errors


def test_issue_metadata_example_parses(repo_root) -> None:
    from rosettalean_worker.runner import parse_issue_metadata

    body = (repo_root / "spec" / "examples" / "issue.md").read_text(encoding="utf-8")
    metadata = parse_issue_metadata(body)
    assert metadata["theorem_id"] == "openpolymath.number_theory.infinitude_of_primes"
    assert metadata["lean_file"].endswith(".lean")
    assert validate(metadata, _schema("issue-meta.schema.json")) == []


def test_issue_body_fixture_parses() -> None:
    from rosettalean_worker.runner import parse_issue_metadata

    metadata = parse_issue_metadata(issue_body(lean_name="OpenPolymath.NumberTheory.exists_prime_gt"))
    assert metadata["theorem_id"] == "openpolymath.number_theory.exists_prime_gt"
    assert metadata["lean_name"] == "OpenPolymath.NumberTheory.exists_prime_gt"


def test_trajectory_records_match_schema(tmp_path) -> None:
    from rosettalean_translator.trajectory import read_trajectory

    path = tmp_path / "t.jsonl"
    writer = TrajectoryWriter(path, trajectory_id="openpolymath.x", task={"type": "nl2lean"})
    writer.event("retrieval", {"query": "q", "candidates": []})
    writer.event("verdict", {"ok": True})
    writer.close()
    schema = _schema("trajectory.schema.json")
    header, events = read_trajectory(path)
    assert header.id == "openpolymath.x"
    raw_header = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    raw_event = json.loads(path.read_text(encoding="utf-8").splitlines()[1])
    assert validate(raw_header, schema) == []
    assert validate(raw_event, schema) == []
    assert len(events) == 2


def test_frontmatter_roundtrip_keeps_types(tmp_path) -> None:
    mapping = {
        "schema_version": 1,
        "id": "openpolymath.x.y",
        "lean_file": "theorems/x/y.lean",
        "status": "open_sorry",
        "source_ref": "arXiv:1234.5678",
        "dependencies": [{"name": "Nat.Prime", "layer": "infrastructure"}],
        "contributors": [{"name": "Ada", "score": 1.5}],
        "joint_attribution": "The Collaboration",
        "trajectory_hash": "",
        "created_at": "2026-01-01T00:00:00Z",
    }
    rendered = render_document(mapping, "# Body\n")
    parsed = parse_frontmatter_text(rendered)
    assert parsed.ok
    assert parsed.mapping["created_at"] == "2026-01-01T00:00:00Z"
    assert parsed.mapping["dependencies"][0]["layer"] == "infrastructure"
    assert parsed.mapping["schema_version"] == 1
    assert validate(dict(parsed.mapping), frontmatter_schema()) == []


def test_packaged_schemas_match_the_specification(repo_root) -> None:
    spec_dir = repo_root / "spec" / "schemas"
    package_dir = repo_root / "verifier" / "rosettalean_verifier" / "schemas"
    names = sorted(path.name for path in spec_dir.glob("*.json"))
    assert names, "no schemas found in spec/schemas"
    for name in names:
        spec_bytes = (spec_dir / name).read_bytes()
        package_bytes = (package_dir / name).read_bytes()
        assert spec_bytes == package_bytes, f"packaged schema {name} is out of sync with spec/schemas"


def test_schema_path_prefers_canonical_spec(repo_root) -> None:
    resolved = schema_path()
    assert resolved.parent == repo_root / "spec" / "schemas"
    assert resolved.name == "rosettalean.schema.json"


def test_spec_documents_exist(repo_root) -> None:
    spec = repo_root / "spec"
    for name in ("README.md", "paired-files.md", "claim-protocol.md", "security.md", "rosettalean.example.toml"):
        assert (spec / name).is_file(), name
    for name in ("rosettalean.schema.json", "frontmatter.schema.json", "dag.schema.json",
                 "trajectory.schema.json", "issue-meta.schema.json"):
        assert (spec / "schemas" / name).is_file(), name
