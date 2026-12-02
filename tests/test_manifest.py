"""rosettalean.toml loading, defaults and schema discipline."""

from __future__ import annotations

import pytest

from rosettalean_verifier.manifest import Manifest, ManifestError, load_schema, schema_path
from rosettalean_verifier.schema import SchemaError, check_schema, validate

from helpers import manifest_text, write_repo


def test_example_manifest_is_valid(repo_root) -> None:
    manifest = Manifest.load(repo_root / "spec" / "rosettalean.example.toml")
    assert manifest.project_name == "openpolymath"
    assert manifest.joint_attribution == "The OpenPolymath Collaboration"
    assert manifest.claim_timeout_hours == 2
    assert manifest.theorems_root == "theorems"
    assert manifest.weights.total() == pytest.approx(1.0)
    assert manifest.verifier_settings["memory_limit"] == "4g"


def test_defaults_are_applied(tmp_path) -> None:
    minimal = """
schema_version = "1.0"

[project]
name = "mini"
joint_attribution = "Mini Collaboration"

[lean]
toolchain = "leanprover/lean4:v4.36.0"
mathlib_revision = "v4.36.0"

[paths]
theorems_root = "theorems"
"""
    path = tmp_path / "rosettalean.toml"
    path.write_text(minimal, encoding="utf-8")
    manifest = Manifest.load(path)
    assert manifest.theorems_root == "theorems"
    assert manifest.trajectory_root == "trajectories"
    assert manifest.dag_root == "dag"
    assert manifest.claim_label == "claimed"
    assert manifest.open_label == "status:open"
    assert manifest.raw["attribution"]["weights"]["compression"] == 0.30
    assert manifest.worker_settings["poll_interval_seconds"] == 30
    assert ".github/**" in manifest.protected_files


def test_weights_must_sum_to_one(tmp_path) -> None:
    base = manifest_text()
    broken = base.replace(
        "[verifier]",
        "[attribution.weights]\ndirect_reference = 0.5\ncompression = 0.5\ndepth = 0.5\nreuse = 0.5\n\n[verifier]",
    )
    path = tmp_path / "rosettalean.toml"
    path.write_text(broken, encoding="utf-8")
    with pytest.raises(ManifestError, match="sum to 1.0"):
        Manifest.load(path)


def test_unknown_key_is_rejected(tmp_path) -> None:
    text = manifest_text() + "\n[unknown_section]\nvalue = 1\n"
    path = tmp_path / "rosettalean.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ManifestError, match="unexpected property"):
        Manifest.load(path)


def test_wrong_schema_version_is_rejected(tmp_path) -> None:
    text = manifest_text().replace('schema_version = "1.0"', 'schema_version = "2.0"')
    path = tmp_path / "rosettalean.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ManifestError):
        Manifest.load(path)


def test_missing_required_section_is_rejected(tmp_path) -> None:
    text = """
schema_version = "1.0"

[project]
name = "mini"
joint_attribution = "Mini"
"""
    path = tmp_path / "rosettalean.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ManifestError, match="missing required property"):
        Manifest.load(path)


def test_invalid_toolchain_pattern_is_rejected(tmp_path) -> None:
    text = manifest_text().replace("leanprover/lean4:v4.36.0", "whatever")
    path = tmp_path / "rosettalean.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ManifestError):
        Manifest.load(path)


def test_find_walks_upwards(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    nested = root / "theorems" / "number_theory"
    nested.mkdir(parents=True, exist_ok=True)
    manifest = Manifest.find(nested)
    assert manifest.source_path == (root / "rosettalean.toml").resolve()


def test_schema_is_closed_subset() -> None:
    schema = load_schema()
    assert schema_path().name == "rosettalean.schema.json"
    assert validate({}, schema)
    with pytest.raises(SchemaError, match="unsupported JSON Schema keyword"):
        check_schema({"type": "object", "$ref": "#/definitions/x"})


def test_maintainer_lookup() -> None:
    manifest = Manifest.from_dict(
        {
            "schema_version": "1.0",
            "project": {"name": "p", "joint_attribution": "J"},
            "lean": {"toolchain": "leanprover/lean4:v4.36.0", "mathlib_revision": "rev"},
            "paths": {"theorems_root": "theorems"},
            "collaboration": {
                "claim_timeout_hours": 2,
                "maintainer_handles": ["Alice", "bob"],
            },
        }
    )
    assert manifest.is_maintainer("@Alice")
    assert manifest.is_maintainer("BOB")
    assert not manifest.is_maintainer("mallory")


def test_manifest_rejects_root_theorems_root() -> None:
    with pytest.raises(ManifestError, match="subdirectory"):
        Manifest.from_dict(
            {
                "schema_version": "1.0",
                "project": {"name": "p", "joint_attribution": "J"},
                "lean": {"toolchain": "leanprover/lean4:v4.36.0", "mathlib_revision": "rev"},
                "paths": {"theorems_root": "."},
                "collaboration": {"claim_timeout_hours": 2},
            }
        )
