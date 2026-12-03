"""Kernel-level statement audit: canonical type comparison and admission wiring."""

from __future__ import annotations

from pathlib import Path

from rosettalean_verifier.admission import AdmissionContext, AdmissionPipeline
from rosettalean_verifier.manifest import Manifest
from rosettalean_verifier.sandbox import CompileResult
from rosettalean_verifier.signature import compare_kernel_types, compare_declarations, kernel_type_digest

from helpers import LEAN_MODULE, LEAN_MODULE_PROVED, commit_all, init_git_repo, manifest_text, unified_diff, write_repo


class FakeCompiler:
    network_enforced = True

    def available(self) -> bool:
        return True

    def compile(self, repo_root, files, *, timeout=None, axiom_targets=None):
        audit = [
            {"file": path, "declaration": declaration, "axioms": [], "ok": True}
            for path, declarations in (axiom_targets or {}).items()
            for declaration in declarations
        ]
        return CompileResult(
            ok=True,
            exit_code=0,
            stdout="",
            stderr="",
            duration_s=0.01,
            diagnostics=[],
            backend="fake",
            network_enforced=True,
            axiom_audit=audit,
        )


def type_for(nat: bool, statements: int = 1) -> dict:
    nat_const = {"k": "const", "n": "Nat", "ls": []}
    bool_const = {"k": "const", "n": "Bool", "ls": []}
    result = nat_const if nat else bool_const
    for _ in range(statements):
        result = {
            "k": "app",
            "f": {"k": "const", "n": "Eq", "ls": [["succ", "0"]]},
            "a": result,
        }
    return result


def test_kernel_types_ignore_metadata_and_accept_semantic_equality() -> None:
    base = {"k": "forall", "bi": "default", "t": {"k": "const", "n": "Nat", "ls": []}, "b": {"k": "bvar", "i": 0}, "pos": [1, 2]}
    head = {"k": "forall", "bi": "default", "t": {"k": "const", "n": "Nat", "ls": []}, "b": {"k": "bvar", "i": 0}, "source": "x"}
    assert compare_kernel_types(base, head) is True
    assert compare_declarations(base, head) is True
    assert kernel_type_digest(base) == kernel_type_digest(head)


def test_kernel_types_detect_changed_types_and_universe_levels() -> None:
    nat = {"k": "const", "n": "Nat", "ls": []}
    different_const = {"k": "const", "n": "Int", "ls": []}
    different_level = {"k": "const", "n": "Nat", "ls": ["u"]}
    assert compare_kernel_types(nat, different_const) is False
    assert compare_kernel_types(nat, different_level) is False
    # fail closed on missing side
    assert compare_kernel_types(None, nat) is False
    assert compare_kernel_types(nat, None) is False


def test_kernel_type_provider_mismatch_rejects_the_pr(tmp_path) -> None:
    repo = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/primes.lean": LEAN_MODULE},
        manifest=manifest_text(),
    )
    init_git_repo(repo)
    commit_all(repo, "base statement")
    repo.joinpath("theorems/number_theory/primes.lean").write_text(LEAN_MODULE_PROVED, encoding="utf-8")
    manifest = Manifest.load(repo / "rosettalean.toml")
    seen: list[tuple[str, str]] = []

    def provider(relative: str, source: str, name: str):
        seen.append((relative, name))
        return type_for("sorry" not in source)

    pipeline = AdmissionPipeline(
        AdmissionContext(
            root=repo.resolve(),
            manifest=manifest,
            diff_text=unified_diff(
                "theorems/number_theory/primes.lean",
                LEAN_MODULE,
                LEAN_MODULE_PROVED,
            ),
            base_rev="HEAD",
            changed_files=["theorems/number_theory/primes.lean"],
            strict=False,
            compiler=FakeCompiler(),
            type_provider=provider,
        )
    )
    report = pipeline.run()
    assert seen, "provider should be consulted for shared declarations"
    kernel = report.stage("kernel_check")
    assert kernel is not None
    assert any(v.rule == "kernel_type_mismatch" for v in kernel.violations)
    assert kernel.details["kernel_types"] == "checked"
    assert report.ok is False


def test_kernel_type_provider_equivalence_passes(tmp_path) -> None:
    repo = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/primes.lean": LEAN_MODULE},
        manifest=manifest_text(),
    )
    init_git_repo(repo)
    commit_all(repo, "base statement")
    repo.joinpath("theorems/number_theory/primes.lean").write_text(LEAN_MODULE_PROVED, encoding="utf-8")
    manifest = Manifest.load(repo / "rosettalean.toml")

    def provider(relative: str, source: str, name: str):
        return type_for(True)

    pipeline = AdmissionPipeline(
        AdmissionContext(
            root=repo.resolve(),
            manifest=manifest,
            diff_text=unified_diff(
                "theorems/number_theory/primes.lean",
                LEAN_MODULE,
                LEAN_MODULE_PROVED,
            ),
            base_rev="HEAD",
            changed_files=["theorems/number_theory/primes.lean"],
            strict=False,
            compiler=FakeCompiler(),
            type_provider=provider,
        )
    )
    report = pipeline.run()
    kernel = report.stage("kernel_check")
    assert kernel is not None
    assert kernel.status == "pass"
    assert not any(v.rule == "kernel_type_mismatch" for v in kernel.violations)


def test_missing_type_provider_is_recorded_as_unavailable(tmp_path) -> None:
    repo = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/primes.lean": LEAN_MODULE_PROVED},
        manifest=manifest_text(),
    )
    init_git_repo(repo)
    commit_all(repo, "base")
    manifest = Manifest.load(repo / "rosettalean.toml")
    pipeline = AdmissionPipeline(
        AdmissionContext(
            root=repo.resolve(),
            manifest=manifest,
            diff_text="",
            base_rev="HEAD",
            changed_files=["theorems/number_theory/primes.lean"],
            strict=False,
            compiler=FakeCompiler(),
        )
    )
    report = pipeline.run()
    kernel = report.stage("kernel_check")
    assert kernel is not None
    assert kernel.details["kernel_types"] == "unavailable"


def test_sandbox_type_provider_is_used_and_mismatch_is_detected(tmp_path, monkeypatch) -> None:
    import rosettalean_meta.driver as meta_driver

    from helpers import LEAN_MODULE, LEAN_MODULE_PROVED, commit_all, init_git_repo, manifest_text, write_repo

    class DockerLikeCompiler:
        network_enforced = True

        def available(self) -> bool:
            return True

        def kernel_type_signature(self, repo_root, relative, source, name, *, meta_lib_dir):
            return type_for("sorry" not in source)

        def compile(self, repo_root, files, *, timeout=None, axiom_targets=None):
            return CompileResult(
                ok=True, exit_code=0, stdout="", stderr="", duration_s=0.01,
                diagnostics=[], backend="docker-like", network_enforced=True,
            )

    monkeypatch.setattr(meta_driver, "ensure_lean_meta", lambda: tmp_path / "meta-lib")
    repo = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/primes.lean": LEAN_MODULE},
        manifest=manifest_text(),
    )
    init_git_repo(repo)
    commit_all(repo, "base statement")
    repo.joinpath("theorems/number_theory/primes.lean").write_text(LEAN_MODULE_PROVED, encoding="utf-8")
    manifest = Manifest.load(repo / "rosettalean.toml")
    pipeline = AdmissionPipeline(
        AdmissionContext(
            root=repo.resolve(),
            manifest=manifest,
            diff_text=unified_diff(
                "theorems/number_theory/primes.lean",
                LEAN_MODULE,
                LEAN_MODULE_PROVED,
            ),
            base_rev="HEAD",
            changed_files=["theorems/number_theory/primes.lean"],
            strict=False,
            compiler=DockerLikeCompiler(),
            require_kernel_types=True,
        )
    )
    report = pipeline.run()
    kernel = report.stage("kernel_check")
    assert kernel is not None
    assert kernel.details["kernel_types"] == "checked"
    assert any(v.rule == "kernel_type_mismatch" for v in kernel.violations)
