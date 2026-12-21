"""RSI anti-mediocrity gates: compression, cross-branch, anchors and folding."""

from __future__ import annotations

import json

import pytest

from rosettalean_meta.dag import build_dag, validate_dag
from rosettalean_meta.rsi import (
    RULE_COMPRESSION_GAIN,
    RULE_CROSS_BRANCH_BRIDGE,
    RULE_HUMAN_ANCHOR_DISTANCE,
    RULE_TRIVIAL_IDENTITY,
    check_compression_gain,
    check_cross_branch_bridge,
    check_human_anchor_distance,
    compression_metric,
    evaluate_rsi,
    node_domain,
    project_layer,
    trivial_identities,
)

GENERATED_AT = "2026-01-01T00:00:00Z"


def make_node(
    node_id: str,
    *,
    module: str | None = None,
    layer: str = "project",
    statement_size: int = 8,
    proof_size: int | None = 20,
    depends_on: tuple[str, ...] = (),
    short: str | None = None,
) -> dict:
    node = {
        "id": node_id,
        "kind": "theorem",
        "layer": layer,
        "declared_in_repo": layer == "project",
        "expr_size": statement_size + (proof_size or 0),
        "statement_size": statement_size,
        "proof_size": proof_size,
        "depth": 0,
        "fanout": 0,
        "is_root": False,
        "depends_on": list(depends_on),
    }
    if module is not None:
        node["module"] = module
    if short is not None:
        node["short"] = short
    return node


def make_dag(root_id: str, nodes: list[dict]) -> dict:
    return build_dag(
        target_name=root_id,
        target_kind="theorem",
        target_statement="True",
        nodes=nodes,
        backend="source-heuristic",
        generated_at=GENERATED_AT,
    )


def expected_metric(pairs: list[tuple[int, int]]) -> float:
    return sum(s / (s + p + 1) for s, p in pairs) / len(pairs)


def compression_dag(root_proof: int, mid_proof: int) -> dict:
    root = "Proj.algebra.root"
    mid = "Proj.number_theory.mid"
    infra = "Mathlib.Data.Nat.base"
    return make_dag(
        root,
        [
            make_node(
                root,
                module="theorems.algebra.root",
                statement_size=4,
                proof_size=root_proof,
                depends_on=(mid,),
                short="root",
            ),
            make_node(
                mid,
                module="theorems.number_theory.mid",
                statement_size=6,
                proof_size=mid_proof,
                depends_on=(infra,),
                short="mid",
            ),
            make_node(
                infra,
                module="Mathlib.Data.Nat.Prime.Infinite",
                layer="infrastructure",
                statement_size=4,
                proof_size=0,
            ),
        ],
    )


def cross_branch_dag(right_module: str) -> dict:
    root = "Proj.number_theory.root"
    left = "Proj.number_theory.left"
    right = "Proj.algebra.right"
    return make_dag(
        root,
        [
            make_node(root, module="theorems.number_theory.root", proof_size=20, depends_on=(left, right)),
            make_node(left, module="theorems.number_theory.left", proof_size=12),
            make_node(right, module=right_module, proof_size=12),
        ],
    )


def anchor_dag(length: int) -> dict:
    root = "Proj.algebra.root"
    segments = [
        ("Proj.number_theory.n1", "theorems.number_theory.n1"),
        ("Proj.geometry.n2", "theorems.geometry.n2"),
        ("Proj.combinatorics.n3", "theorems.combinatorics.n3"),
    ]
    selected = segments[:length]
    nodes = [
        make_node(
            root,
            module="theorems.algebra.root",
            proof_size=20,
            depends_on=(selected[0][0],),
        )
    ]
    for index, (node_id, module) in enumerate(selected):
        dependency = (selected[index + 1][0],) if index + 1 < len(selected) else ()
        nodes.append(make_node(node_id, module=module, proof_size=12, depends_on=dependency))
    return make_dag(root, nodes)


def trivial_dag(root_proof_size: int = 20) -> dict:
    root = "Proj.algebra.root"
    mid = "Proj.number_theory.mid"
    infra = "Mathlib.Data.Nat.base"
    return make_dag(
        root,
        [
            make_node(
                root,
                module="theorems.algebra.root",
                statement_size=4,
                proof_size=root_proof_size,
                depends_on=(mid,),
            ),
            make_node(
                mid,
                module="theorems.number_theory.mid",
                statement_size=6,
                proof_size=3,
                depends_on=(infra,),
            ),
            make_node(
                infra,
                module="Mathlib.Data.Nat.Prime.Infinite",
                layer="infrastructure",
                statement_size=4,
                proof_size=0,
            ),
        ],
    )


def write_dag(path, dag: dict):
    path.write_text(json.dumps(dag, indent=2), encoding="utf-8")
    return path


MANIFEST_TEXT = """schema_version = "1.0"

[project]
name = "rsitest"
joint_attribution = "Test Collective"

[lean]
toolchain = "leanprover/lean4:v4.36.0"
mathlib_revision = "v4.36.0"

[paths]
theorems_root = "theorems"

[collaboration]
claim_timeout_hours = 2

[rsi]
min_compression_gain = 0.9
require_cross_branch_bridge = false
max_human_anchor_distance = 1
trivial_identity_policy = "fold"
"""


# --------------------------------------------------------------------------- #
# compression metric
# --------------------------------------------------------------------------- #
def test_compression_metric_is_bounded_project_mean() -> None:
    dag = compression_dag(8, 12)
    project = project_layer(dag)
    assert [node["id"] for node in project] == ["Proj.algebra.root", "Proj.number_theory.mid"]
    metric = compression_metric(dag)
    assert metric == pytest.approx(expected_metric([(4, 8), (6, 12)]))
    assert 0.0 <= metric < 1.0


def test_compression_metric_uses_statement_fallback_for_missing_proof() -> None:
    dag = make_dag(
        "Proj.algebra.root",
        [
            make_node(
                "Proj.algebra.root",
                module="theorems.algebra.root",
                statement_size=5,
                proof_size=None,
            )
        ],
    )
    # proof size unknown -> p = s -> share = 5 / (5 + 5 + 1)
    assert compression_metric(dag) == pytest.approx(5 / 11)


def test_compression_metric_requires_project_layer() -> None:
    dag = make_dag(
        "Mathlib.only",
        [
            make_node(
                "Mathlib.only",
                module="Mathlib.Data.Nat.Prime.Infinite",
                layer="infrastructure",
                statement_size=4,
                proof_size=0,
            )
        ],
    )
    with pytest.raises(ValueError, match="no project-layer nodes"):
        compression_metric(dag)


def test_check_compression_gain_pass_regress_and_threshold() -> None:
    base = compression_dag(8, 12)
    improved = compression_dag(4, 6)
    regressed = compression_dag(12, 18)
    assert check_compression_gain(base, improved, 0.15) is None
    violation = check_compression_gain(base, regressed, 0.15)
    assert violation is not None
    assert violation.rule == RULE_COMPRESSION_GAIN
    assert "required compression gain 0.1500" in violation.message
    assert "base metric" in violation.message
    assert "head metric" in violation.message
    assert violation.node_id is None
    assert violation.remediation
    # a demanding threshold fails even a real improvement
    assert check_compression_gain(base, improved, 0.5) is not None


def test_evaluate_compression_gate_passes_for_verified_base() -> None:
    base = compression_dag(8, 12)
    head = compression_dag(4, 6)
    report = evaluate_rsi(head, base_dag=base, base_status="verified")
    assert report.ok, report.to_dict()
    compression = report.details["gates"]["compression_gain"]
    assert compression["status"] == "passed"
    assert compression["base_metric"] == pytest.approx(expected_metric([(4, 8), (6, 12)]))
    assert compression["head_metric"] == pytest.approx(expected_metric([(4, 4), (6, 6)]))
    base_metric = compression_metric(base)
    expected_gain = (compression_metric(head) - base_metric) / base_metric
    assert compression["gain"] == pytest.approx(expected_gain)
    assert compression["required"] == pytest.approx(0.15)
    assert report.details["gates"]["cross_branch_bridge"]["status"] == "passed"


def test_evaluate_compression_gate_fails_for_regression() -> None:
    base = compression_dag(8, 12)
    regressed = compression_dag(12, 18)
    report = evaluate_rsi(regressed, base_dag=base, base_status="verified")
    assert not report.ok
    assert [violation.rule for violation in report.violations] == [RULE_COMPRESSION_GAIN]
    compression = report.details["gates"]["compression_gain"]
    assert compression["status"] == "failed"
    assert compression["gain"] < 0.0
    assert "required compression gain 0.1500" in report.violations[0].message


def test_evaluate_compression_gate_is_skipped_without_verified_base() -> None:
    base = compression_dag(8, 12)
    head = compression_dag(12, 18)
    report = evaluate_rsi(head, base_dag=base, base_status="open_sorry")
    assert report.ok
    compression = report.details["gates"]["compression_gain"]
    assert compression["status"] == "skipped"
    assert "open_sorry" in compression["reason"]
    report = evaluate_rsi(head, base_dag=None, base_status="verified")
    compression = report.details["gates"]["compression_gain"]
    assert compression["status"] == "skipped"
    assert "base DAG" in compression["reason"]
    report = evaluate_rsi(head)
    assert report.details["gates"]["compression_gain"]["status"] == "skipped"


# --------------------------------------------------------------------------- #
# cross-branch bridge
# --------------------------------------------------------------------------- #
def test_cross_branch_same_domain_fails() -> None:
    dag = cross_branch_dag("theorems.number_theory.right")
    violation = check_cross_branch_bridge(dag)
    assert violation is not None
    assert violation.rule == RULE_CROSS_BRANCH_BRIDGE
    assert "number_theory" in violation.message
    assert "at least 2 distinct domains" in violation.message


def test_cross_branch_two_domains_passes() -> None:
    dag = cross_branch_dag("theorems.algebra.right")
    assert check_cross_branch_bridge(dag) is None


def test_evaluate_cross_branch_gate_reports_failure_and_domains() -> None:
    same = cross_branch_dag("theorems.number_theory.right")
    report = evaluate_rsi(same)
    assert not report.ok
    assert [violation.rule for violation in report.violations] == [RULE_CROSS_BRANCH_BRIDGE]
    cross = report.details["gates"]["cross_branch_bridge"]
    assert cross["status"] == "failed"
    assert cross["domains"] == ["number_theory"]

    two = cross_branch_dag("theorems.algebra.right")
    report = evaluate_rsi(two)
    assert report.ok, report.to_dict()
    assert set(report.details["gates"]["cross_branch_bridge"]["domains"]) == {"number_theory", "algebra"}


def test_cross_branch_target_ids_and_namespace_fallback() -> None:
    root = "OpenPolymath.NumberTheory.root"
    left = "OpenPolymath.NumberTheory.left"
    right = "OpenPolymath.Algebra.right"
    dag = make_dag(
        root,
        [
            make_node(root, proof_size=20, depends_on=(left, right)),
            make_node(left, proof_size=12),
            make_node(right, proof_size=12),
        ],
    )
    assert node_domain({"id": right, "module": None}) == "algebra"
    assert node_domain({"id": "x", "module": "theorems/number_theory/primes.lean"}) == "number_theory"
    assert check_cross_branch_bridge(dag) is None
    assert check_cross_branch_bridge(dag, [left]) is not None


# --------------------------------------------------------------------------- #
# human anchor distance
# --------------------------------------------------------------------------- #
def test_anchor_distance_one_passes_and_zero_passes() -> None:
    dag = anchor_dag(1)
    assert check_human_anchor_distance(dag, 2, {"Proj.number_theory.n1"}) is None
    assert check_human_anchor_distance(dag, 2, {"Proj.algebra.root"}) is None
    report = evaluate_rsi(dag, anchors={"Proj.number_theory.n1"})
    assert report.ok, report.to_dict()
    anchor = report.details["gates"]["human_anchor_distance"]
    assert anchor["status"] == "passed"
    assert anchor["distance"] == 1


def test_anchor_distance_two_passes_and_three_fails() -> None:
    dag = anchor_dag(2)
    assert check_human_anchor_distance(dag, 2, {"Proj.geometry.n2"}) is None
    report = evaluate_rsi(dag, anchors={"Proj.geometry.n2"})
    assert report.ok
    assert report.details["gates"]["human_anchor_distance"]["distance"] == 2

    long_dag = anchor_dag(3)
    violation = check_human_anchor_distance(long_dag, 2, {"Proj.combinatorics.n3"})
    assert violation is not None
    assert violation.rule == RULE_HUMAN_ANCHOR_DISTANCE
    assert "3 dependency edge(s)" in violation.message
    assert "maximum of 2" in violation.message
    assert check_human_anchor_distance(long_dag, 3, {"Proj.combinatorics.n3"}) is None
    report = evaluate_rsi(long_dag, anchors={"Proj.combinatorics.n3"})
    assert not report.ok
    assert [violation.rule for violation in report.violations] == [RULE_HUMAN_ANCHOR_DISTANCE]
    anchor = report.details["gates"]["human_anchor_distance"]
    assert anchor["status"] == "failed"
    assert anchor["distance"] == 3


def test_anchor_gate_requires_dependency_edges() -> None:
    dag = make_dag(
        "Proj.algebra.root",
        [make_node("Proj.algebra.root", module="theorems.algebra.root", proof_size=20)],
    )
    violation = check_human_anchor_distance(dag, 2, {"GitHub.Euclid"})
    assert violation is not None
    assert "no dependency edges" in violation.message
    report = evaluate_rsi(dag, anchors={"GitHub.Euclid"})
    assert not report.ok
    assert report.details["gates"]["human_anchor_distance"]["distance"] is None


def test_anchor_gate_is_skipped_without_anchors() -> None:
    report = evaluate_rsi(anchor_dag(1))
    anchor = report.details["gates"]["human_anchor_distance"]
    assert anchor["status"] == "skipped"
    assert "no anchored node ids" in anchor["reason"]


# --------------------------------------------------------------------------- #
# trivial identities
# --------------------------------------------------------------------------- #
def test_trivial_identities_require_small_proof_and_no_project_dependency() -> None:
    dag = trivial_dag()
    assert trivial_identities(dag) == ["Proj.number_theory.mid"]
    # a wrapper with a project-layer dependency is not trivial, even with a
    # tiny proof term, because it forwards real project structure.
    wrapper = trivial_dag(root_proof_size=2)
    assert trivial_identities(wrapper) == ["Proj.number_theory.mid"]


def test_evaluate_trivial_fold_is_not_a_failure() -> None:
    report = evaluate_rsi(trivial_dag())
    assert report.ok
    trivial = report.details["gates"]["trivial_identity"]
    assert trivial["status"] == "folded"
    assert trivial["node_ids"] == ["Proj.number_theory.mid"]
    assert trivial["policy"] == "fold"


def test_evaluate_trivial_reject_is_a_failure() -> None:
    report = evaluate_rsi(trivial_dag(), trivial_identity_policy="reject")
    assert not report.ok
    assert [violation.rule for violation in report.violations] == [RULE_TRIVIAL_IDENTITY]
    violation = report.violations[0]
    assert violation.node_id == "Proj.number_theory.mid"
    assert "reject" in violation.message
    assert report.details["gates"]["trivial_identity"]["status"] == "failed"


def test_evaluate_rejects_unknown_trivial_policy() -> None:
    with pytest.raises(ValueError, match="trivial_identity_policy"):
        evaluate_rsi(trivial_dag(), trivial_identity_policy="ignore")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def test_cli_rsi_pass_prints_readable_block(tmp_path, capsys) -> None:
    from rosettalean_meta.cli import main

    base = write_dag(tmp_path / "base.json", compression_dag(8, 12))
    head = write_dag(tmp_path / "head.json", compression_dag(4, 6))
    anchors = tmp_path / "anchors.json"
    anchors.write_text(json.dumps(["mid"]), encoding="utf-8")
    assert validate_dag(json.loads(head.read_text(encoding="utf-8"))) == []
    code = main(
        [
            "rsi",
            "--dag",
            str(head),
            "--base-dag",
            str(base),
            "--base-status",
            "verified",
            "--anchor-file",
            str(anchors),
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "RSI gates for Proj.algebra.root" in out
    assert "compression_gain" in out
    assert "cross_branch_bridge" in out
    assert "human_anchor_distance" in out
    assert "trivial_identity" in out
    assert "RESULT: PASS" in out


def test_cli_rsi_failure_and_json_payload(tmp_path, capsys) -> None:
    from rosettalean_meta.cli import main

    dag = write_dag(tmp_path / "same_domain.json", cross_branch_dag("theorems.number_theory.right"))
    assert main(["rsi", "--dag", str(dag)]) == 2
    out = capsys.readouterr().out
    assert "RESULT: FAIL" in out
    assert "cross_branch_bridge" in out

    assert main(["rsi", "--dag", str(dag), "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["violation_count"] == 1
    assert [violation["rule"] for violation in payload["violations"]] == [RULE_CROSS_BRANCH_BRIDGE]
    assert payload["details"]["gates"]["compression_gain"]["status"] == "skipped"


def test_cli_rsi_config_defaults_and_flag_overrides(tmp_path, capsys) -> None:
    from rosettalean_meta.cli import main

    base = write_dag(tmp_path / "base.json", compression_dag(8, 12))
    head = write_dag(tmp_path / "head.json", compression_dag(4, 6))
    config = tmp_path / "rosettalean.toml"
    config.write_text(MANIFEST_TEXT, encoding="utf-8")
    common = [
        "rsi",
        "--dag",
        str(head),
        "--base-dag",
        str(base),
        "--base-status",
        "verified",
        "--config",
        str(config),
    ]
    assert main([*common, "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    details = payload["details"]
    assert details["config"]["min_compression_gain"] == pytest.approx(0.9)
    assert details["config"]["require_cross_branch_bridge"] is False
    assert details["config"]["max_human_anchor_distance"] == 1
    assert details["config"]["trivial_identity_policy"] == "fold"
    assert details["gates"]["compression_gain"]["status"] == "failed"
    assert details["gates"]["cross_branch_bridge"]["status"] == "disabled"

    # CLI flags override the manifest and make the exact same run pass.
    override = [*common, "--min-compression-gain", "0.10", "--max-anchor-distance", "0", "--json"]
    assert main(override) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["details"]["config"]["min_compression_gain"] == pytest.approx(0.10)
    assert payload["details"]["config"]["max_human_anchor_distance"] == 0
    assert payload["details"]["gates"]["compression_gain"]["status"] == "passed"


def test_cli_rsi_reject_policy_from_config(tmp_path, capsys) -> None:
    from rosettalean_meta.cli import main

    dag = write_dag(tmp_path / "trivial.json", trivial_dag())
    config = tmp_path / "rosettalean.toml"
    reject_text = MANIFEST_TEXT.replace(
        'trivial_identity_policy = "fold"', 'trivial_identity_policy = "reject"'
    )
    config.write_text(reject_text, encoding="utf-8")
    assert main(["rsi", "--dag", str(dag), "--config", str(config)]) == 2
    out = capsys.readouterr().out
    assert "trivial_identity" in out
    assert "rejected 1 trivial declaration(s)" in out


def test_cli_rsi_rejects_bad_anchor_file_and_bad_dag(tmp_path, capsys) -> None:
    from rosettalean_meta.cli import main

    dag = write_dag(tmp_path / "dag.json", compression_dag(4, 6))
    anchors = tmp_path / "anchors.json"
    anchors.write_text(json.dumps(["Ghost.node"]), encoding="utf-8")
    assert main(["rsi", "--dag", str(dag), "--anchor-file", str(anchors)]) == 2
    assert "not found in DAG nodes" in capsys.readouterr().err

    broken = tmp_path / "broken.json"
    broken.write_text("{}", encoding="utf-8")
    assert main(["rsi", "--dag", str(broken)]) == 2
    assert "cannot load DAG" in capsys.readouterr().err

    missing = tmp_path / "missing.json"
    assert main(["rsi", "--dag", str(missing)]) == 2


# --------------------------------------------------------------------------- #
# label separation: task:refactor-compress vs task:conjecture-rsi
# --------------------------------------------------------------------------- #
def _single_domain_dag(root_proof: int, mid_proof: int) -> dict:
    root = "Proj.seed_inequalities.root"
    mid = "Proj.seed_inequalities.mid"
    infra = "Mathlib.Data.Real.Basic"
    return make_dag(
        root,
        [
            make_node(
                root,
                module="theorems.seed_inequalities.cauchy_schwarz",
                statement_size=10,
                proof_size=root_proof,
                depends_on=(mid,),
                short="root",
            ),
            make_node(
                mid,
                module="theorems.seed_inequalities.amgm_two",
                statement_size=10,
                proof_size=mid_proof,
                depends_on=(infra,),
                short="mid",
            ),
            make_node(
                infra,
                module="Mathlib.Data.Real.Basic",
                layer="infrastructure",
                statement_size=4,
                proof_size=0,
            ),
        ],
    )


def test_refactor_compress_label_allows_single_domain_with_sufficient_gain() -> None:
    base = _single_domain_dag(30, 30)
    head = _single_domain_dag(10, 10)
    report = evaluate_rsi(
        head,
        min_compression_gain=0.15,
        require_cross_branch_bridge=True,
        base_dag=base,
        base_status="verified",
        applies_to_labels=["task:conjecture-rsi", "task:refactor-compress"],
        labels=["task:refactor-compress"],
    )
    assert report.ok is True, report.to_dict()
    assert report.violations == []
    assert report.details["scope"]["in_scope"] is True
    assert report.details["scope"]["mode"] == "refactor_single_branch"
    assert report.details["gates"]["compression_gain"]["status"] == "passed"
    cross = report.details["gates"]["cross_branch_bridge"]
    assert cross["status"] == "informational"
    assert cross["scope"] == "refactor_single_branch"
    assert any(item["rule"] == RULE_CROSS_BRANCH_BRIDGE for item in report.details["informational_violations"])


def test_refactor_compress_label_still_enforces_compression_anchor_and_trivial() -> None:
    base = _single_domain_dag(10, 10)
    uncompressed = _single_domain_dag(10, 10)
    failed_gain = evaluate_rsi(
        uncompressed,
        min_compression_gain=0.15,
        require_cross_branch_bridge=True,
        base_dag=base,
        base_status="verified",
        applies_to_labels=["task:conjecture-rsi", "task:refactor-compress"],
        labels=["task:refactor-compress"],
    )
    assert failed_gain.ok is False
    assert [v.rule for v in failed_gain.violations] == [RULE_COMPRESSION_GAIN]
    assert failed_gain.details["gates"]["cross_branch_bridge"]["status"] == "informational"

    # Human anchor distance and trivial_identity_policy=reject remain enforced.
    long_dag = anchor_dag(3)
    failed_anchor = evaluate_rsi(
        long_dag,
        require_cross_branch_bridge=True,
        max_human_anchor_distance=2,
        anchors={"Proj.combinatorics.n3"},
        applies_to_labels=["task:conjecture-rsi", "task:refactor-compress"],
        labels=["task:refactor-compress"],
    )
    assert failed_anchor.ok is False
    assert [v.rule for v in failed_anchor.violations] == [RULE_HUMAN_ANCHOR_DISTANCE]

    failed_trivial = evaluate_rsi(
        trivial_dag(),
        require_cross_branch_bridge=True,
        trivial_identity_policy="reject",
        applies_to_labels=["task:conjecture-rsi", "task:refactor-compress"],
        labels=["task:refactor-compress"],
    )
    assert failed_trivial.ok is False
    assert [v.rule for v in failed_trivial.violations] == [RULE_TRIVIAL_IDENTITY]


def test_conjecture_rsi_label_enforces_cross_branch_bridge() -> None:
    base = _single_domain_dag(30, 30)
    head = _single_domain_dag(10, 10)
    single_domain = evaluate_rsi(
        head,
        min_compression_gain=0.15,
        require_cross_branch_bridge=True,
        base_dag=base,
        base_status="verified",
        applies_to_labels=["task:conjecture-rsi", "task:refactor-compress"],
        labels=["task:conjecture-rsi"],
    )
    assert single_domain.ok is False
    assert [v.rule for v in single_domain.violations] == [RULE_CROSS_BRANCH_BRIDGE]
    assert single_domain.details["gates"]["cross_branch_bridge"]["status"] == "failed"

    # Having both labels still enforces cross_branch_bridge.
    both_labels = evaluate_rsi(
        head,
        min_compression_gain=0.15,
        require_cross_branch_bridge=True,
        base_dag=base,
        base_status="verified",
        applies_to_labels=["task:conjecture-rsi", "task:refactor-compress"],
        labels=["task:refactor-compress", "task:conjecture-rsi"],
    )
    assert both_labels.ok is False
    assert [v.rule for v in both_labels.violations] == [RULE_CROSS_BRANCH_BRIDGE]

    # Two-domain conjecture-rsi passes all gates.
    two_domain = evaluate_rsi(
        compression_dag(4, 6),
        min_compression_gain=0.15,
        require_cross_branch_bridge=True,
        base_dag=compression_dag(8, 12),
        base_status="verified",
        applies_to_labels=["task:conjecture-rsi", "task:refactor-compress"],
        labels=["task:conjecture-rsi"],
    )
    assert two_domain.ok is True
    assert two_domain.details["gates"]["cross_branch_bridge"]["status"] == "passed"



def test_source_preview_distinguishes_unchanged_imports_from_proposals():
    dag = trivial_dag()
    mid = "Proj.number_theory.mid"
    dag["generator"]["backend"] = "source-heuristic"
    assert not evaluate_rsi(dag, trivial_identity_policy="reject").ok
    result = evaluate_rsi(dag, trivial_identity_policy="reject", unchanged_source_dependencies={mid})
    assert result.ok
    assert result.details["gates"]["trivial_identity"]["unchanged_source_dependencies"] == [mid]
    dag["generator"]["backend"] = "lean-meta"
    assert not evaluate_rsi(dag, trivial_identity_policy="reject", unchanged_source_dependencies={mid}).ok
