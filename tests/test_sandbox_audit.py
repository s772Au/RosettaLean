"""Kernel axiom audit and sorry-warning enforcement in the sandbox layer."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from rosettalean_verifier.sandbox import (
    ALLOWED_AXIOMS,
    LocalSandbox,
    SandboxConfig,
    build_axiom_check_source,
    parse_axiom_output,
    parse_sorry_warnings,
)

from helpers import manifest_text, write_repo


def test_build_axiom_check_appends_print_commands() -> None:
    source = "namespace X\ntheorem foo : True := trivial\nend X\n"
    probe = build_axiom_check_source(source, ["X.foo", "X.bar"])
    assert probe.startswith("namespace X")
    assert "#print axioms X.foo" in probe
    assert "#print axioms X.bar" in probe


def test_parse_sorry_warnings_recognises_lean_transcript() -> None:
    transcript = (
        "theorems/x/y.lean:3:0: warning: declaration uses 'sorry'\n"
        "theorems/x/y.lean:4:0: error: unknown identifier\n"
    )
    assert parse_sorry_warnings(transcript)
    assert parse_sorry_warnings("theorems/x/y.lean:3:0: warning: unused variable") == []


def test_parse_axiom_output_allows_only_the_kernel_whitelist() -> None:
    output = (
        "'X.foo' does not depend on any axioms\n"
        "'X.bar' depends on axioms: [propext, Classical.choice, Quot.sound]\n"
        "'X.bad' depends on axioms: [sorryAx]\n"
        "'X.custom' depends on axioms: [propext, My.axiom]\n"
    )
    entries, problems = parse_axiom_output(output, ["X.foo", "X.bar", "X.bad", "X.custom", "X.missing"])
    by_name = {entry["declaration"]: entry for entry in entries}
    assert by_name["X.foo"]["ok"] is True
    assert by_name["X.bar"]["ok"] is True
    assert by_name["X.bad"]["ok"] is False
    assert by_name["X.bad"]["unexpected"] == ["sorryAx"]
    assert by_name["X.custom"]["ok"] is False
    assert by_name["X.missing"]["ok"] is False
    assert any("sorryAx" in problem for problem in problems)
    assert any("no #print axioms result" in problem for problem in problems)
    assert set(ALLOWED_AXIOMS) == {"propext", "Classical.choice", "Quot.sound"}


def test_local_sandbox_rejects_sorry_warnings_even_on_exit_zero(monkeypatch, tmp_path) -> None:
    repo = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/x.lean": "theorem x : True := by trivially done\n"},
        manifest=manifest_text(),
    )
    sandbox = LocalSandbox(lake_bin="lake")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/lake")
    monkeypatch.setattr(
        subprocess,
        "run",
        _fake_runner("theorems/number_theory/x.lean:1:0: warning: declaration uses 'sorry'\n", []),
    )
    result = sandbox.compile(str(repo), ["theorems/number_theory/x.lean"])
    assert result.ok is False
    assert "sorry_warning" in result.failed_checks
    assert result.sorry_warnings


def _fake_runner(stdout: str, axiom_outputs: list[str]):
    def run(argv, **kwargs):
        text = " ".join(str(part) for part in argv)
        if "RosettaLeanAxiomCheck" in text:
            payload = axiom_outputs.pop(0) if axiom_outputs else ""
            return subprocess.CompletedProcess(argv, 0, payload, "")
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    return run


def test_local_sandbox_axiom_audit_accepts_clean_declarations(monkeypatch, tmp_path) -> None:
    repo = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/x.lean": "theorem x : True := trivial\n"},
        manifest=manifest_text(),
    )
    sandbox = LocalSandbox(lake_bin="lake")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/lake")
    monkeypatch.setattr(
        subprocess,
        "run",
        _fake_runner("", ["'X.foo' depends on axioms: [propext, Classical.choice, Quot.sound]\n"]),
    )
    result = sandbox.compile(
        str(repo),
        ["theorems/number_theory/x.lean"],
        axiom_targets={"theorems/number_theory/x.lean": ["X.foo"]},
    )
    assert result.ok is True
    assert result.axiom_audit and result.axiom_audit[0]["ok"] is True


def test_local_sandbox_axiom_audit_rejects_custom_axioms(monkeypatch, tmp_path) -> None:
    repo = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/x.lean": "theorem x : True := trivial\n"},
        manifest=manifest_text(),
    )
    sandbox = LocalSandbox(lake_bin="lake")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/lake")
    monkeypatch.setattr(
        subprocess,
        "run",
        _fake_runner("", ["'X.foo' depends on axioms: [propext, Lean.trustCompiler]\n"]),
    )
    result = sandbox.compile(
        str(repo),
        ["theorems/number_theory/x.lean"],
        axiom_targets={"theorems/number_theory/x.lean": ["X.foo"]},
    )
    assert result.ok is False
    assert "axiom_audit" in result.failed_checks
    assert any("Lean.trustCompiler" in diagnostic.message for diagnostic in result.diagnostics)


def test_docker_argv_mounts_mathlib_cache_and_axiom_targets(tmp_path) -> None:
    from rosettalean_verifier.sandbox import DockerSandbox

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "theorems").mkdir()
    (repo / "theorems" / "x.lean").write_text("theorem x : True := trivial\n", encoding="utf-8")
    packages = repo / ".lake" / "packages" / "mathlib"
    packages.mkdir(parents=True)
    (packages / "Mathlib.olean").write_bytes(b"olean")
    sandbox = DockerSandbox(SandboxConfig())
    argv = sandbox.build_argv(
        repo,
        ["theorems/x.lean"],
        axiom_targets={"theorems/x.lean": ["X.x"]},
    )
    joined = " ".join(argv)
    assert "--network=none" in joined
    assert ":/deps/packages:ro" in joined
    targets_arg = next(item for item in argv if item.startswith("ROSETTALEAN_AXIOM_TARGETS="))
    payload = json.loads(targets_arg.split("=", 1)[1])
    assert payload == {"theorems/x.lean": ["X.x"]}
