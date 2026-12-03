"""Git-blame attribution, contribution scoring and PR preview rendering."""

from __future__ import annotations

import json

import pytest

from rosettalean_meta.attribution import authorship_from_authors, authorship_from_git
from rosettalean_meta.dag import build_dag, node_map
from rosettalean_meta.report import (
    render_attribution_table,
    render_contributor_block,
    render_pr_preview,
)
from rosettalean_meta.scoring import AttributionConfig, ScoringError, score_dag

from helpers import LEAN_MODULE, LEAN_MODULE_PROVED, build_downstream_repo, commit_all


SYNTHETIC_DAG = {
    "schema_version": "1.0",
    "target": {"name": "A.root", "kind": "theorem"},
    "generator": {"backend": "source-heuristic", "version": "0.1.0"},
    "generated_at": "2026-01-01T00:00:00Z",
    "nodes": [
        {"id": "A.root", "short": "root", "kind": "theorem", "layer": "project", "declared_in_repo": True,
         "expr_size": 10, "statement_size": 4, "proof_size": 3, "depth": 0, "fanout": 0, "is_root": True,
         "depends_on": ["A.compact"]},
        {"id": "A.compact", "short": "compact", "kind": "theorem", "layer": "project", "declared_in_repo": True,
         "expr_size": 25, "statement_size": 20, "proof_size": 4, "depth": 1, "fanout": 1, "is_root": False,
         "depends_on": []},
        {"id": "A.bloated", "short": "bloated", "kind": "theorem", "layer": "project", "declared_in_repo": True,
         "expr_size": 205, "statement_size": 4, "proof_size": 200, "depth": 1, "fanout": 0, "is_root": False,
         "depends_on": []},
    ],
    "edges": [
        {"from": "A.root", "to": "A.compact", "kind": "value"},
        {"from": "A.root", "to": "A.bloated", "kind": "value"},
    ],
    "roots": ["A.root"],
    "sbom": {"infrastructure": [], "project": ["A.root", "A.compact", "A.bloated"]},
    "metrics": {"node_count": 3, "edge_count": 2, "infrastructure_count": 0, "project_count": 3, "max_depth": 1},
}


@pytest.fixture()
def git_repo(tmp_path):
    from helpers import init_git_repo, manifest_text, write_repo

    path = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/primes.lean": LEAN_MODULE},
        manifest=manifest_text(),
    )
    init_git_repo(path)
    ada = commit_all(path, "ada adds the statement", name="Ada Lovelace", email="ada@example.com")
    path.joinpath("theorems/number_theory/primes.lean").write_text(LEAN_MODULE_PROVED, encoding="utf-8")
    grace = commit_all(path, "grace proves it", name="Grace Hopper", email="grace@example.com")
    return path, ada, grace


def test_git_blame_splits_declaration_between_authors(git_repo) -> None:
    path, ada, grace = git_repo
    from rosettalean_meta.driver import extract_artifacts

    result = extract_artifacts(
        root=path,
        lean_file="theorems/number_theory/primes.lean",
        lean_name="OpenPolymath.NumberTheory.exists_prime_gt",
        backend="source",
    )
    authorship = authorship_from_git(path, result.dag, rev="HEAD")
    shares = authorship.by_node["OpenPolymath.NumberTheory.exists_prime_gt"]
    total = sum(share["share"] for share in shares)
    assert total == pytest.approx(1.0)
    authors = {share["email"] for share in shares}
    assert authors <= {"ada@example.com", "grace@example.com"}
    assert authorship.warnings == []


def test_scoring_orders_contributors_by_weighted_metrics() -> None:
    authorship = {
        "A.root": [{"id": "ada", "name": "Ada", "handle": "ada", "share": 1.0}],
        "A.compact": [{"id": "grace", "name": "Grace", "handle": "grace", "share": 1.0}],
        "A.bloated": [{"id": "mallory", "name": "Mallory", "handle": "mallory", "share": 1.0}],
    }
    result = score_dag(SYNTHETIC_DAG, authorship, joint_attribution="The Collaboration")
    names = [contributor.name for contributor in result.contributors]
    # v1.1 backbone protection: the root theorem's author keeps the dominant share
    # even when a compact helper compresses well and a bloated helper is large.
    assert names[0] == "Ada"
    scores = {contributor.name: contributor.score for contributor in result.contributors}
    assert scores["Ada"] >= 50.0
    # the bloated proof earns no compression credit, so volume cannot buy rank
    assert scores["Grace"] > scores["Mallory"]
    assert result.node_scores["A.compact"] > 0


def test_scoring_includes_direct_reference_and_contributions_list() -> None:
    authorship = {
        "A.root": [{"id": "grace", "name": "Grace", "share": 1.0}],
        "A.compact": [{"id": "ada", "name": "Ada", "share": 1.0}],
    }
    result = score_dag(SYNTHETIC_DAG, authorship)
    assert result.nodes_scored == 3
    assert result.unattributed == ["A.bloated"]
    ada = next(contributor for contributor in result.contributors if contributor.name == "Ada")
    assert [entry["declaration"] for entry in ada.contributions] == ["A.compact"]


def test_scoring_requires_authorship() -> None:
    with pytest.raises(ScoringError, match="attributed to a contributor"):
        score_dag(SYNTHETIC_DAG, {})


def test_attribution_budget_caps_lemma_farming() -> None:
    # A spammer splits work into 20 tiny wrapper lemmas that the root theorem
    # references directly; before P1-04 every direct reference minted fresh score,
    # so 20 junk lemmas could outrank the author of the actual proof.
    nodes = [
        {
            "id": "A.root",
            "short": "root",
            "kind": "theorem",
            "layer": "project",
            "declared_in_repo": True,
            "statement_size": 20,
            "proof_size": 400,
            "depth": 0,
            "fanout": 20,
            "is_root": True,
            "depends_on": [f"A.junk{i}" for i in range(20)],
        }
    ]
    edges = []
    for index in range(20):
        node_id = f"A.junk{index}"
        nodes.append(
            {
                "id": node_id,
                "short": f"junk{index}",
                "kind": "theorem",
                "layer": "project",
                "declared_in_repo": True,
                "statement_size": 2,
                "proof_size": 1,
                "depth": 1,
                "fanout": 0,
                "is_root": False,
                "depends_on": [],
            }
        )
        edges.append({"from": "A.root", "to": node_id, "kind": "value"})
    dag = {
        "schema_version": "1.0",
        "target": {"name": "A.root", "kind": "theorem"},
        "nodes": nodes,
        "edges": edges,
        "roots": ["A.root"],
        "sbom": {"infrastructure": [], "project": [node["id"] for node in nodes]},
        "metrics": {"node_count": len(nodes)},
        "generator": {"backend": "source-heuristic", "version": "0.1.0"},
        "generated_at": "2026-01-01T00:00:00Z",
    }
    authorship = {
        "A.root": [{"id": "real", "name": "Real Prover", "share": 1.0}],
    }
    for index in range(20):
        authorship[f"A.junk{index}"] = [{"id": "spam", "name": "Spammer", "share": 1.0}]
    result = score_dag(dag, authorship, joint_attribution="The Collaboration")
    scores = {contributor.name: contributor.score for contributor in result.contributors}
    assert [contributor.name for contributor in result.contributors][0] == "Real Prover"
    assert scores["Real Prover"] > scores.get("Spammer", 0.0)
    # fixed per-target budget: total credit cannot grow by adding junk lemmas
    assert sum(scores.values()) == pytest.approx(100.0, abs=1.0)
    assert scores.get("Spammer", 0.0) < 25.0


def test_trivial_identity_policy_reject_zeroes_tiny_wrappers() -> None:
    dag = {
        "schema_version": "1.0",
        "target": {"name": "A.root", "kind": "theorem"},
        "nodes": [
            {"id": "A.root", "short": "root", "kind": "theorem", "layer": "project", "declared_in_repo": True,
             "statement_size": 20, "proof_size": 300, "depth": 0, "fanout": 1, "is_root": True,
             "depends_on": ["A.wrapper"]},
            {"id": "A.wrapper", "short": "wrapper", "kind": "theorem", "layer": "project", "declared_in_repo": True,
             "statement_size": 2, "proof_size": 1, "depth": 1, "fanout": 0, "is_root": False, "depends_on": []},
        ],
        "edges": [{"from": "A.root", "to": "A.wrapper", "kind": "value"}],
        "roots": ["A.root"],
        "sbom": {"infrastructure": [], "project": ["A.root", "A.wrapper"]},
        "metrics": {"node_count": 2},
        "generator": {"backend": "source-heuristic", "version": "0.1.0"},
        "generated_at": "2026-01-01T00:00:00Z",
    }
    authorship = {
        "A.root": [{"id": "real", "name": "Real", "share": 1.0}],
        "A.wrapper": [{"id": "wrapper", "name": "Wrapper", "share": 1.0}],
    }
    folded = score_dag(dag, authorship)
    assert folded.node_scores["A.wrapper"] < folded.node_scores["A.root"] / 10
    rejected = score_dag(dag, authorship, config=AttributionConfig(trivial_identity_policy="reject"))
    assert rejected.node_scores["A.wrapper"] == 0.0


def test_blank_and_comment_lines_cannot_steal_authorship(git_repo) -> None:
    from rosettalean_meta.driver import extract_artifacts
    from rosettalean_meta.attribution import authorship_from_git

    path, ada, grace = git_repo
    # Mallory inserts blank lines and a comment banner *inside* the declaration.
    source = (path / "theorems/number_theory/primes.lean").read_text(encoding="utf-8")
    sabotaged = source.replace("  obtain ⟨p, hpn, hp⟩ := Nat.exists_infinite_primes n", "-- banner\n\n\n  obtain ⟨p, hpn, hp⟩ := Nat.exists_infinite_primes n")
    (path / "theorems/number_theory/primes.lean").write_text(sabotaged, encoding="utf-8")
    commit_all(path, "mallory adds blank lines", name="Mallory", email="mallory@example.com")
    result = extract_artifacts(
        root=path,
        lean_file="theorems/number_theory/primes.lean",
        lean_name="OpenPolymath.NumberTheory.exists_prime_gt",
        backend="source",
    )
    ownership = authorship_from_git(path, result.dag, rev="HEAD")
    shares = ownership.by_node["OpenPolymath.NumberTheory.exists_prime_gt"]
    emails = {share["email"] for share in shares}
    assert "mallory@example.com" not in emails
    assert sum(share["share"] for share in shares) == pytest.approx(1.0)


def test_weights_must_sum_to_one() -> None:
    with pytest.raises(ScoringError, match="sum to 1.0"):
        AttributionConfig(weights={"direct_reference": 0.5, "compression": 0.5, "depth": 0.5, "reuse": 0.5})


def test_min_score_and_tie_ordering() -> None:
    dag = build_dag(
        target_name="A.t",
        target_kind="theorem",
        nodes=[
            {"id": "A.t", "short": "t", "kind": "theorem", "layer": "project", "declared_in_repo": True,
             "expr_size": 2, "statement_size": 1, "proof_size": 1, "depth": 0, "fanout": 0, "is_root": True,
             "depends_on": []},
        ],
        backend="source-heuristic",
    )
    authorship = {"A.t": [{"id": "a", "name": "Zoe", "share": 1.0}]}
    result = score_dag(dag, authorship, config=AttributionConfig(min_score=100.0))
    assert len(result.contributors) == 1  # never drop everyone


def test_authorship_from_explicit_mapping() -> None:
    dag = SYNTHETIC_DAG
    authors = [
        {"declaration": "A.compact", "name": "Grace", "email": "grace@example.com", "share": 0.5},
        {"declaration": "A.compact", "name": "Ada", "email": "ada@example.com", "share": 0.5},
    ]
    authorship = authorship_from_authors(dag, authors)
    shares = authorship.by_node["A.compact"]
    assert pytest.approx(sum(share["share"] for share in shares)) == 1.0
    assert len(shares) == 2


def test_contributor_block_rendering() -> None:
    authorship = {
        "A.root": [{"id": "ada", "name": "Ada", "handle": "ada", "share": 1.0}],
        "A.compact": [{"id": "grace", "name": "Grace", "handle": "grace", "share": 1.0}],
    }
    result = score_dag(SYNTHETIC_DAG, authorship, joint_attribution="The Collaboration")
    block = render_contributor_block(result)
    assert block.startswith("## Contributors")
    assert "The Collaboration" in block
    # root backbone author first, joint attribution last
    assert block.index("Ada") < block.index("Grace")
    assert result.frontmatter_contributors()[0]["score"] > 0


def test_attribution_table_and_preview() -> None:
    authorship = {
        "A.root": [{"id": "ada", "name": "Ada", "handle": "ada", "share": 1.0}],
        "A.compact": [{"id": "grace", "name": "Grace", "handle": "grace", "share": 1.0}],
    }
    head = score_dag(SYNTHETIC_DAG, authorship, joint_attribution="The Collaboration")
    table = render_attribution_table(
        [{"name": "Ada", "handle": "ada", "score": 1.0}],
        head.frontmatter_contributors(),
    )
    assert table[0].startswith("| contributor")
    preview = render_pr_preview(head=head, head_dag=SYNTHETIC_DAG)
    assert "Attribution preview" in preview or "contributor" in preview
    assert "The Collaboration" in preview
    assert "infrastructure" in preview.lower()


def test_scoring_fixture_dag_from_file(repo_root) -> None:
    dag = json.loads(
        (repo_root / "spec" / "examples" / "dag" / "number_theory__infinitude_of_primes.json").read_text(encoding="utf-8")
    )
    nodes = node_map(dag)
    authorship = {
        "OpenPolymath.NumberTheory.exists_prime_gt": [
            {"id": "ada", "name": "Ada Lovelace", "handle": "ada", "share": 1.0}
        ],
        "OpenPolymath.NumberTheory.infinitude_of_primes": [
            {"id": "grace", "name": "Grace Hopper", "handle": "grace", "share": 1.0}
        ],
    }
    result = score_dag(dag, authorship, joint_attribution="The OpenPolymath Collaboration")
    assert {contributor.name for contributor in result.contributors} == {"Ada Lovelace", "Grace Hopper"}
    assert "Nat.exists_infinite_primes" in result.infrastructure_names
