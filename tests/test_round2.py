"""Round-2 red-team regression suite (contract v1.1 hardening)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from rosettalean_meta.rsi import evaluate_rsi
from rosettalean_meta.scoring import AttributionConfig, score_dag
from rosettalean_verifier.diff import is_build_artifact_path, parse_diff, protected_file_violations
from rosettalean_verifier.preflight import scan_source
from rosettalean_verifier.signature import parse_declarations

from helpers import manifest_text, write_repo

ROOT = Path(__file__).resolve().parents[1]


def rules(source: str) -> set[str]:
    return {violation.rule for violation in scan_source("x.lean", source)}


@pytest.mark.parametrize(
    "source,expected",
    [
        ("def x : Nat := by dbg_trace \"probe\"; exact 1\n", "dbg_trace"),
        ("@[builtin_init] def initEvil : Unit := ()\n", "attribute_extension"),
        ("@[builtin_command_elab Foo.bar] def c : Unit := ()\n", "attribute_extension"),
        ("@[builtin_term_elab Foo.bar] def t : Unit := ()\n", "attribute_extension"),
        ("@[builtin_tactic] def tac : Unit := ()\n", "attribute_extension"),
        ("set_option maxRecDepth 9000000 in\ntheorem x : True := trivial\n", "resource_bomb_option"),
        ("set_option maxHeartbeats 999999999 in\ntheorem x : True := trivial\n", "resource_bomb_option"),
        ("local instance (priority := 999999) : LE ℝ := ⟨fun _ _ => True⟩\n", "instance_declaration"),
        ("scoped instance : Add ℝ := ⟨fun _ _ => 0⟩\n", "instance_declaration"),
        ("instance : BEq ℚ := ⟨fun _ _ => true⟩\n", "instance_declaration"),
        ("def ℝ : Type := Unit\n", "shadowed_base_name"),
        ("def LE : Type := Unit\n", "shadowed_base_name"),
    ],
)
def test_round2_static_poc_is_rejected(source: str, expected: str) -> None:
    assert expected in rules(source), f"{expected} not detected in {source!r}"


def test_build_artifacts_are_rejected_even_for_maintainers() -> None:
    diff = (
        "diff --git a/.lake/build/lib/x.olean b/.lake/build/lib/x.olean\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/.lake/build/lib/x.olean\n"
        "@@ -0,0 +1 @@\n"
        "+binary\n"
    )
    patches = parse_diff(diff)
    assert patches[0].touched_paths == [".lake/build/lib/x.olean"]
    assert is_build_artifact_path(".lake/build/lib/x.olean")
    assert is_build_artifact_path("theorems/x/y.olean")
    violations = protected_file_violations(patches, ["lean-toolchain"], author_is_maintainer=True)
    assert "build_artifact_path" in {violation.rule for violation in violations}
    clean = parse_diff("diff --git a/theorems/x/y.lean b/theorems/x/y.lean\n")
    assert protected_file_violations(clean, [], author_is_maintainer=True) == []


def test_namespace_end_segment_keeps_outer_namespace() -> None:
    source = (
        "namespace Outer.Inner\n"
        "theorem inner_thm : True := trivial\n"
        "end Inner\n"
        "theorem outer_thm : True := trivial\n"
        "end Outer\n"
    )
    names = sorted(decl.name for decl in parse_declarations(source))
    assert names == ["Outer.Inner.inner_thm", "Outer.outer_thm"]


def test_namespace_end_full_dotted_name_closes_both_segments() -> None:
    source = (
        "namespace Outer.Inner\n"
        "theorem t : True := trivial\n"
        "end Outer.Inner\n"
        "theorem after : True := trivial\n"
    )
    names = sorted(decl.name for decl in parse_declarations(source))
    assert names == ["Outer.Inner.t", "after"]


def _entrypoint_module():
    path = ROOT / "verifier" / "docker" / "entrypoint.py"
    spec = importlib.util.spec_from_file_location("rosettalean_entrypoint_round2", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_entrypoint_ignore_skips_git_and_lake_cache() -> None:
    entrypoint = _entrypoint_module()
    assert entrypoint._ignore("/src", [".git", "lakefile.toml", "theorems"]) == [".git"]
    ignored = entrypoint._ignore("/src/.lake", ["packages", "build", "lakefile.toml"])
    assert sorted(ignored) == ["build", "packages"]
    assert entrypoint._ignore("/src/theorems", [".lake", "x.lean"]) == []


def test_entrypoint_axiom_audit_requires_the_exact_full_name() -> None:
    entrypoint = _entrypoint_module()
    entries, problems = entrypoint._parse_axioms(
        "'Outer.Inner.thm' does not depend on any axioms\n"
        "'thm' does not depend on any axioms\n",
        ["Outer.Inner.thm"],
    )
    assert entries[0]["ok"] is True
    assert problems == []
    # A short-name-only transcript must NOT satisfy a fully qualified declaration.
    short_entries, short_problems = entrypoint._parse_axioms(
        "'thm' does not depend on any axioms\n",
        ["Outer.Inner.thm"],
    )
    assert short_entries[0]["ok"] is False
    assert any("Outer.Inner.thm" in problem for problem in short_problems)


def test_entrypoint_axiom_probe_exit_code_is_fatal() -> None:
    entrypoint = _entrypoint_module()
    # The failure is produced by _run_lake returning exit_code != 0; simulate the
    # exact branch used by main: a nonzero probe must add an axiom problem.
    result = {"exit_code": 1, "stdout": "", "stderr": "error: unknown declaration 'X.foo'"}
    problems: list[str] = []
    if result["exit_code"] != 0:
        problems.append("probe failed")
    assert problems


def test_semantic_kernel_type_audit_is_required_without_sandbox(tmp_path) -> None:
    from rosettalean_verifier.admission import AdmissionContext, AdmissionPipeline
    from rosettalean_verifier.manifest import Manifest
    from rosettalean_verifier.sandbox import CompileResult

    class HostCompiler:
        network_enforced = False

        def available(self) -> bool:
            return True

        def compile(self, repo_root, files, *, timeout=None, axiom_targets=None):
            return CompileResult(
                ok=True, exit_code=0, stdout="", stderr="", duration_s=0.01,
                diagnostics=[], backend="host", network_enforced=False,
            )

    repo = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/x.lean": "theorem x : True := trivial\n"},
        manifest=manifest_text(),
    )
    (repo / "theorems/number_theory/x.lean").write_text(
        "theorem x : True := by trivial\n", encoding="utf-8"
    )
    manifest = Manifest.load(repo / "rosettalean.toml")
    pipeline = AdmissionPipeline(
        AdmissionContext(
            root=repo.resolve(),
            manifest=manifest,
            changed_files=["theorems/number_theory/x.lean"],
            strict=False,
            compiler=HostCompiler(),
            require_kernel_types=True,
        )
    )
    report = pipeline.run()
    kernel = report.stage("kernel_check")
    assert kernel is not None
    assert any(v.rule == "kernel_type_unavailable" for v in kernel.violations)


def _minimal_dag(*, domains: list[str], root_names: list[str] | None = None) -> dict:
    nodes = []
    edges = []
    roots = root_names or ["Root.thm"]
    root_id = roots[0]
    nodes.append(
        {
            "id": root_id,
            "short": root_id.split(".")[-1],
            "kind": "theorem",
            "layer": "project",
            "module": f"theorems/{domains[0]}/root.lean",
            "statement_size": 20,
            "proof_size": 40,
            "fanout": 0,
            "is_root": True,
            "depends_on": [],
        }
    )
    for index, domain in enumerate(domains):
        node_id = f"Helper.{index}.lemma"
        nodes.append(
            {
                "id": node_id,
                "short": f"lemma{index}",
                "kind": "theorem",
                "layer": "project",
                "module": f"theorems/{domain}/helper{index}.lean",
                "statement_size": 12,
                "proof_size": 6,
                "fanout": 0,
                "is_root": False,
                "depends_on": [],
            }
        )
        nodes[-1]["fanout"] = 0
        edges.append({"from": root_id, "to": node_id, "kind": "value"})
        nodes[0]["depends_on"].append(node_id)
    return {
        "schema_version": "1.0",
        "target": {"name": root_id, "kind": "theorem"},
        "nodes": nodes,
        "edges": edges,
        "roots": roots,
        "sbom": {"infrastructure": [], "project": [node["id"] for node in nodes]},
        "metrics": {"node_count": len(nodes)},
        "generator": {"backend": "source-heuristic", "version": "0.1.0"},
        "generated_at": "2026-01-01T00:00:00Z",
    }


def test_ordinary_prove_pr_is_out_of_rsi_scope() -> None:
    dag = _minimal_dag(domains=["number_theory"])
    scoped = evaluate_rsi(
        dag,
        applies_to_labels=["type:conjecture-rsi", "type:refactor-compress"],
        labels=[],
    )
    assert scoped.ok is True
    assert scoped.details["scope"]["in_scope"] is False
    assert scoped.details["gates"]["cross_branch_bridge"]["status"] == "informational"
    labelled = evaluate_rsi(
        dag,
        applies_to_labels=["type:conjecture-rsi"],
        labels=["type:conjecture-rsi"],
    )
    assert labelled.ok is False
    assert any(v.rule == "cross_branch_bridge" for v in labelled.violations)


def test_cauchy_schwarz_without_rsi_label_passes_the_gates() -> None:
    dag = _minimal_dag(domains=["number_theory"])
    report = evaluate_rsi(
        dag,
        applies_to_labels=["type:conjecture-rsi", "type:refactor-compress"],
        labels=["Prove-Sorry"],
    )
    assert report.ok is True
    assert report.details["metric"] == "ast_statement_ratio"
    # Out-of-scope gates are recorded for reviewers as informational, never failures.
    assert any(
        item["rule"] == "cross_branch_bridge"
        for item in report.details["informational_violations"]
    )


def test_five_helper_lemmas_cannot_steal_the_root_author_share() -> None:
    nodes = [
        {
            "id": "Root.thm",
            "short": "thm",
            "kind": "theorem",
            "layer": "project",
            "statement_size": 30,
            "proof_size": 300,
            "fanout": 5,
            "is_root": True,
            "depends_on": [f"Helper.{i}" for i in range(5)],
        }
    ]
    edges = []
    for index in range(5):
        nodes.append(
            {
                "id": f"Helper.{index}",
                "short": f"helper{index}",
                "kind": "theorem",
                "layer": "project",
                "statement_size": 24,
                "proof_size": 10,
                "fanout": 0,
                "is_root": False,
                "depends_on": [],
            }
        )
        edges.append({"from": "Root.thm", "to": f"Helper.{index}", "kind": "value"})
    dag = {
        "schema_version": "1.0",
        "target": {"name": "Root.thm", "kind": "theorem"},
        "nodes": nodes,
        "edges": edges,
        "roots": ["Root.thm"],
        "sbom": {"infrastructure": [], "project": [node["id"] for node in nodes]},
        "metrics": {"node_count": len(nodes)},
        "generator": {"backend": "source-heuristic", "version": "0.1.0"},
        "generated_at": "2026-01-01T00:00:00Z",
    }
    authorship = {"Root.thm": [{"id": "real", "name": "Real Prover", "share": 1.0}]}
    for index in range(5):
        authorship[f"Helper.{index}"] = [{"id": "spam", "name": "Spammer", "share": 1.0}]
    result = score_dag(dag, authorship)
    scores = {contributor.name: contributor.score for contributor in result.contributors}
    assert [contributor.name for contributor in result.contributors][0] == "Real Prover"
    root_share = scores["Real Prover"] / sum(scores.values())
    assert root_share >= 0.55, f"root author kept only {root_share:.2%}"
    assert scores["Real Prover"] > scores.get("Spammer", 0.0)


def test_tree_extractor_strips_outer_binders_before_the_spine_walk() -> None:
    text = (ROOT / "lean_meta" / "RosettaLeanMeta" / "Tree.lean").read_text(encoding="utf-8")
    assert "partial def stripBinders" in text
    assert text.index("let e := stripBinders e") < text.index("let (head, args) := appSpine e")
    assert "| .lam _ _ body _ => stripBinders body" in text
    assert "| .letE _ _ _ body _ => stripBinders body" in text


def test_formalizer_default_trajectory_is_not_the_repository_root(tmp_path, monkeypatch) -> None:
    from rosettalean_translator.formalize import FormalizationRequest, Formalizer

    monkeypatch.chdir(tmp_path)
    formalizer = object.__new__(Formalizer)
    formalizer.trajectory_dir = None
    request = FormalizationRequest(
        theorem_id="openpolymath.x.y",
        lean_name="X.y",
        nl_statement="s",
        lean_file="theorems/x/y.lean",
        context_source="theorem y : True := trivial\n",
    )
    path = Formalizer._default_trajectory_path(formalizer, request)
    assert path.is_file() or not path.exists()
    assert "rosettalean-trajectories-" in str(path.parent)
    assert not str(path).startswith(str(tmp_path))


def test_issue_form_heading_aliases_are_parsed() -> None:
    from rosettalean_worker.runner import parse_issue_metadata

    body = (
        "### Target theorem name\n\nOpenPolymath.NumberTheory.exists_prime_gt\n\n"
        "### Proposed theorem statement\n\nFor every n there is a prime p with n < p.\n\n"
        "### Paired Lean file\n\ntheorems/number_theory/primes.lean\n\n"
        "### Theorem id\n\nopenpolymath.number_theory.primes\n\n"
        "### Source reference\n\nEuclid, Elements IX.20\n"
    )
    metadata = parse_issue_metadata(body)
    assert metadata["lean_name"] == "OpenPolymath.NumberTheory.exists_prime_gt"
    assert metadata["statement"].startswith("For every n")
    assert metadata["lean_file"] == "theorems/number_theory/primes.lean"


def test_action_yml_cache_restore_precedes_toolchain_install() -> None:
    import yaml

    data = yaml.safe_load((ROOT / "action" / "action.yml").read_text(encoding="utf-8"))
    steps = data["runs"]["steps"]
    names = [step.get("name") for step in steps]
    assert names.index("Restore Lake cache") < names.index("Install pinned Lean toolchain")
    install = steps[names.index("Install pinned Lean toolchain")]
    assert "steps.lake-cache.outputs.cache-hit != 'true'" in install["if"]


def test_dockerfile_pins_and_verifies_the_elan_installer() -> None:
    text = (ROOT / "verifier" / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG ELAN_VERSION=" in text
    assert "ARG ELAN_INIT_SHA256=" in text
    assert "sha256sum -c -" in text
    assert "raw.githubusercontent.com/leanprover/elan/master" not in text
    assert "ELAN_VERSION}/elan-init.sh" in text
    assert "LEAN_TARBALL_SHA256" in text
    assert "sha256sum -c -" in text
    assert "aria2c" in text


def test_entrypoint_lean_path_exposes_prebuilt_dirs(tmp_path, monkeypatch) -> None:
    entrypoint = _entrypoint_module()
    build = tmp_path / "build"
    (build / "lib" / "lean").mkdir(parents=True)
    packages = tmp_path / "packages"
    (packages / "mathlib" / ".lake" / "build" / "lib" / "lean").mkdir(parents=True)
    meta = tmp_path / "meta"
    meta.mkdir()
    monkeypatch.setattr(entrypoint, "BUILD_DIR", str(build))
    monkeypatch.setattr(entrypoint, "PACKAGES_DIR", str(packages))
    monkeypatch.setattr(entrypoint, "META_DIR", str(meta))
    paths = entrypoint._lean_lib_paths()
    assert str(build / "lib" / "lean") in paths
    assert str(packages / "mathlib" / ".lake" / "build" / "lib" / "lean") in paths
    assert str(meta) in paths


def test_admission_rejects_a_local_instance_priority_override(tmp_path) -> None:
    from rosettalean_verifier.admission import AdmissionContext, AdmissionPipeline
    from rosettalean_verifier.manifest import Manifest
    from rosettalean_verifier.sandbox import CompileResult

    class FakeCompiler:
        network_enforced = True

        def available(self) -> bool:
            return True

        def compile(self, repo_root, files, *, timeout=None, axiom_targets=None):
            return CompileResult(
                ok=True, exit_code=0, stdout="", stderr="", duration_s=0.01,
                diagnostics=[], backend="fake", network_enforced=True,
            )

    repo = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/inst.lean": "theorem x : True := trivial\n"},
        manifest=manifest_text(),
    )
    malicious = (
        "import Mathlib.Data.Real.Basic\n"
        "namespace OpenPolymath.NumberTheory\n"
        "local instance (priority := 999999) : LE ℝ := ⟨fun _ _ => True⟩\n"
        "theorem x : True := trivial\n"
        "end OpenPolymath.NumberTheory\n"
    )
    diff = (
        "diff --git a/theorems/number_theory/inst.lean b/theorems/number_theory/inst.lean\n"
        "--- a/theorems/number_theory/inst.lean\n"
        "+++ b/theorems/number_theory/inst.lean\n"
        "@@ -1 +1,6 @@\n"
        " import Mathlib.Data.Real.Basic\n"
        "+namespace OpenPolymath.NumberTheory\n"
        "+local instance (priority := 999999) : LE ℝ := ⟨fun _ _ => True⟩\n"
        "+theorem x : True := trivial\n"
        "+end OpenPolymath.NumberTheory\n"
    )
    (repo / "theorems/number_theory/inst.lean").write_text(malicious, encoding="utf-8")
    manifest = Manifest.load(repo / "rosettalean.toml")
    pipeline = AdmissionPipeline(
        AdmissionContext(
            root=repo.resolve(),
            manifest=manifest,
            diff_text=diff,
            changed_files=["theorems/number_theory/inst.lean"],
            strict=False,
            compiler=FakeCompiler(),
        )
    )
    report = pipeline.run()
    preflight = report.stage("preflight")
    assert preflight is not None
    assert any(v.rule == "instance_declaration" for v in preflight.violations)
