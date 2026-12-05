"""Proof DAG construction, layering, schema conformance and merging."""

from __future__ import annotations

import json

import pytest

from rosettalean_meta.dag import (
    build_dag,
    canonical_dag_hash,
    dag_summary,
    finalize_dag,
    load_dag,
    merge_dags,
    node_map,
    project_nodes,
    validate_dag,
)
from rosettalean_meta.driver import extract_artifacts
from rosettalean_meta.source_extract import (
    collect_declarations,
    extract_dag_from_source,
    extract_proof_tree_from_source,
)

from helpers import build_downstream_repo


def test_source_dag_layers_and_metrics(tmp_path) -> None:
    fixture = build_downstream_repo(tmp_path, proved=True)
    result = extract_artifacts(
        root=fixture.path,
        lean_file="theorems/number_theory/primes.lean",
        lean_name="OpenPolymath.NumberTheory.exists_prime_gt",
        backend="source",
    )
    dag = result.dag
    assert result.backend == "source-heuristic"
    assert validate_dag(dag) == []
    nodes = node_map(dag)
    assert nodes["OpenPolymath.NumberTheory.exists_prime_gt"]["layer"] == "project"
    assert nodes["OpenPolymath.NumberTheory.exists_prime_gt"]["depth"] == 0
    assert nodes["OpenPolymath.NumberTheory.exists_prime_gt"]["is_root"] is True
    # the referenced Mathlib lemma is infrastructure material
    assert any(
        node["layer"] == "infrastructure" and "exists_infinite_primes" in node["id"]
        for node in dag["nodes"]
    ), dag["sbom"]
    assert dag["metrics"]["infrastructure_count"] >= 1
    assert dag["metrics"]["project_count"] >= 1
    assert dag["target"]["statement"].startswith("exists_prime_gt")
    assert dag["target"]["statement_hash"].startswith("sha256:")


def test_declarations_index_is_namespace_qualified(tmp_path) -> None:
    fixture = build_downstream_repo(tmp_path)
    index = collect_declarations(fixture.path, theorems_root="theorems")
    qualified = [name for name in index if not name.startswith("short:")]
    assert qualified == ["OpenPolymath.NumberTheory.exists_prime_gt"]
    assert index[qualified[0]].module == "theorems.number_theory.primes"


def test_canonical_hash_is_deterministic(tmp_path) -> None:
    fixture = build_downstream_repo(tmp_path)
    parameters = dict(
        root=fixture.path,
        lean_file="theorems/number_theory/primes.lean",
        lean_name="OpenPolymath.NumberTheory.exists_prime_gt",
        generated_at="2026-01-01T00:00:00Z",
    )
    first = extract_dag_from_source(**parameters)
    second = extract_dag_from_source(**parameters)
    assert canonical_dag_hash(first) == canonical_dag_hash(second)
    assert validate_dag(first) == []


def test_dag_validation_catches_unknown_dependency() -> None:
    dag = build_dag(
        target_name="A.t",
        target_kind="theorem",
        target_statement="True",
        nodes=[
            {
                "id": "A.t",
                "kind": "theorem",
                "layer": "project",
                "declared_in_repo": True,
                "expr_size": 3,
                "statement_size": 2,
                "proof_size": 1,
                "depth": 0,
                "fanout": 0,
                "is_root": True,
                "depends_on": ["Missing.node"],
            }
        ],
        backend="source-heuristic",
        local_names=["A.t"],
    )
    dag["nodes"][0]["depends_on"].append("Missing.node")
    errors = validate_dag(dag)
    assert any("Missing.node" in error for error in errors)


def test_finalize_computes_depth_and_fanout() -> None:
    dag = build_dag(
        target_name="A.root",
        target_kind="theorem",
        target_statement="True",
        nodes=[
            {"id": "A.root", "short": "root", "kind": "theorem", "layer": "project", "declared_in_repo": True,
             "expr_size": 6, "statement_size": 2, "proof_size": 4, "depth": 0, "fanout": 0, "is_root": True,
             "depends_on": ["A.mid"]},
            {"id": "A.mid", "short": "mid", "kind": "theorem", "layer": "project", "declared_in_repo": True,
             "expr_size": 8, "statement_size": 3, "proof_size": 5, "depth": 0, "fanout": 0, "is_root": False,
             "depends_on": ["M.base"]},
            {"id": "M.base", "short": "base", "kind": "theorem", "layer": "infrastructure", "declared_in_repo": False,
             "expr_size": 4, "statement_size": 4, "proof_size": 0, "depth": 0, "fanout": 0, "is_root": False,
             "depends_on": []},
        ],
        backend="source-heuristic",
        local_names=["A.root", "A.mid"],
    )
    nodes = node_map(dag)
    assert nodes["A.root"]["depth"] == 0
    assert nodes["A.mid"]["depth"] == 1
    assert nodes["M.base"]["depth"] == 2
    assert nodes["A.mid"]["fanout"] == 1
    # fanout counts project dependents, so the infrastructure leaf is referenced
    # by A.mid once; it still earns no authorial credit because of its layer.
    assert nodes["M.base"]["fanout"] == 1
    assert dag["sbom"]["project"] == ["A.mid", "A.root"]
    assert dag["sbom"]["infrastructure"] == ["M.base"]
    assert dag["metrics"]["max_depth"] == 2


def test_unreachable_nodes_are_pruned() -> None:
    dag = build_dag(
        target_name="A.root",
        target_kind="theorem",
        nodes=[
            {"id": "A.root", "short": "root", "kind": "theorem", "layer": "project", "declared_in_repo": True,
             "expr_size": 1, "statement_size": 1, "proof_size": 0, "depth": 0, "fanout": 0, "is_root": True,
             "depends_on": []},
            {"id": "A.orphan", "short": "orphan", "kind": "theorem", "layer": "project", "declared_in_repo": True,
             "expr_size": 1, "statement_size": 1, "proof_size": 0, "depth": 0, "fanout": 0, "is_root": False,
             "depends_on": []},
        ],
        backend="source-heuristic",
    )
    assert node_map(dag).keys() == {"A.root"}


def test_merge_dags_unions_roots(tmp_path) -> None:
    fixture = build_downstream_repo(tmp_path)
    one = extract_dag_from_source(
        root=fixture.path,
        lean_file="theorems/number_theory/primes.lean",
        lean_name="OpenPolymath.NumberTheory.exists_prime_gt",
    )
    two = build_dag(
        target_name="Other.theorem",
        target_kind="theorem",
        nodes=[
            {"id": "Other.theorem", "short": "theorem", "kind": "theorem", "layer": "project", "declared_in_repo": True,
             "expr_size": 2, "statement_size": 1, "proof_size": 1, "depth": 0, "fanout": 0, "is_root": True,
             "depends_on": []}
        ],
        backend="source-heuristic",
    )
    merged = merge_dags([one, two])
    assert set(merged["roots"]) == {"OpenPolymath.NumberTheory.exists_prime_gt", "Other.theorem"}
    assert validate_dag(merged) == []
    assert len(project_nodes(merged)) >= 2


def test_dag_summary_and_load(tmp_path) -> None:
    fixture = build_downstream_repo(tmp_path)
    dag = extract_dag_from_source(
        root=fixture.path,
        lean_file="theorems/number_theory/primes.lean",
        lean_name="OpenPolymath.NumberTheory.exists_prime_gt",
    )
    path = tmp_path / "dag.json"
    path.write_text(json.dumps(dag), encoding="utf-8")
    assert load_dag(path)["target"]["name"] == dag["target"]["name"]
    summary = dag_summary(dag)
    assert summary["backend"] == "source-heuristic"
    assert summary["root_hash"].startswith("sha256:")


def test_proof_tree_is_extracted_from_source(tmp_path) -> None:
    fixture = build_downstream_repo(tmp_path)
    source = (fixture.path / "theorems/number_theory/primes.lean").read_text(encoding="utf-8")
    tree = extract_proof_tree_from_source(source, "OpenPolymath.NumberTheory.exists_prime_gt")
    assert tree["tree"]["id"] == "g0"
    assert tree["tree"]["children"], tree
    assert tree["backend"] == "source-heuristic"


def test_spec_example_dag_is_valid(repo_root) -> None:
    path = repo_root / "spec" / "examples" / "dag" / "number_theory__infinitude_of_primes.json"
    dag = json.loads(path.read_text(encoding="utf-8"))
    assert validate_dag(dag) == []


def test_dag_requires_roots() -> None:
    with pytest.raises(ValueError, match="no valid root"):
        finalize_dag({"nodes": [{"id": "x", "layer": "project", "depends_on": []}], "roots": ["missing"]})


def test_extract_artifacts_docker_backend_sets_generator_backend(tmp_path) -> None:
    fixture = build_downstream_repo(tmp_path, proved=True)

    class FakeSandbox:
        def extract_dag_tree(self, repo_root, lean_file, source, lean_name, local_names, *, meta_lib_dir=None, timeout=None):
            raw_dag = {
                "schema_version": "1.0",
                "target": {"name": lean_name, "kind": "theorem", "source_file": "", "statement": ""},
                "generator": {"backend": "lean-meta", "version": "0.1.0", "toolchain": ""},
                "generated_at": "2026-01-01T00:00:00Z",
                "nodes": [
                    {
                        "id": lean_name,
                        "short": "exists_prime_gt",
                        "kind": "theorem",
                        "layer": "project",
                        "declared_in_repo": True,
                        "expr_size": 10,
                        "statement_size": 4,
                        "proof_size": 6,
                        "depth": 0,
                        "fanout": 0,
                        "is_root": True,
                        "depends_on": ["Nat.exists_infinite_primes"],
                    },
                    {
                        "id": "Nat.exists_infinite_primes",
                        "short": "exists_infinite_primes",
                        "kind": "theorem",
                        "layer": "infrastructure",
                        "declared_in_repo": False,
                        "expr_size": 5,
                        "statement_size": 5,
                        "proof_size": 0,
                        "depth": 0,
                        "fanout": 0,
                        "is_root": False,
                        "depends_on": [],
                    },
                ],
                "edges": [{"from": lean_name, "to": "Nat.exists_infinite_primes", "kind": "value"}],
                "roots": [lean_name],
                "sbom": {"infrastructure": ["Nat.exists_infinite_primes"], "project": [lean_name]},
                "metrics": {"node_count": 2, "edge_count": 1, "infrastructure_count": 1, "project_count": 1, "max_depth": 1},
            }
            return raw_dag, None

    result = extract_artifacts(
        root=fixture.path,
        lean_file="theorems/number_theory/primes.lean",
        lean_name="OpenPolymath.NumberTheory.exists_prime_gt",
        backend="lean",
        sandbox=FakeSandbox(),
        meta_lib_dir=tmp_path,
    )
    assert result.backend == "lean-meta-docker"
    assert result.dag["generator"]["backend"] == "lean-meta-docker"
    assert validate_dag(result.dag) == []
