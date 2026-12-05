"""Sandbox argument construction, backend selection and admission gating."""

from __future__ import annotations

import subprocess

import pytest

from rosettalean_verifier.admission import AdmissionContext, AdmissionPipeline, run_admission
from rosettalean_verifier.manifest import Manifest
from rosettalean_verifier.sandbox import (
    CompileResult,
    Diagnostic,
    DockerSandbox,
    LocalSandbox,
    SandboxConfig,
    SandboxUnavailable,
    parse_diagnostics,
    select_compiler,
)

from helpers import LEAN_MODULE, commit_all, init_git_repo, manifest_text, unified_diff, write_repo


def test_docker_argv_has_all_isolation_flags() -> None:
    config = SandboxConfig(image="rosettalean/verifier:test", memory_limit="2g", cpu_limit=1.5, pids_limit=128)
    sandbox = DockerSandbox(config)
    argv = sandbox.build_argv("/tmp/repo", ["theorems/number_theory/x.lean"])
    joined = " ".join(argv)
    assert "--network=none" in argv
    assert "--memory=2g" in argv
    assert "--memory-swap=2g" in argv
    assert "--cpus=1.5" in argv
    assert "--pids-limit=128" in argv
    assert "--read-only" in argv
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges" in argv
    assert any(part.endswith(":/src:ro") for part in argv)
    assert "--tmpfs=/tmp:rw,noexec,nosuid,size=512m,mode=1777" in argv
    assert "--tmpfs=/work:rw,exec,nosuid,size=2g,mode=1777" in argv
    assert argv[-1] == "theorems/number_theory/x.lean"
    assert "rosettalean/verifier:test" in argv
    assert "/usr/local/bin/rosettalean-entrypoint" not in argv
    assert any(part == "rosettalean/verifier:test" for part in argv)


def test_docker_unavailable_without_binary(monkeypatch) -> None:
    sandbox = DockerSandbox(SandboxConfig())
    monkeypatch.setattr("rosettalean_verifier.sandbox.shutil.which", lambda name: None)
    assert sandbox.available() is False


def test_local_sandbox_argv_and_env() -> None:
    sandbox = LocalSandbox(timeout_seconds=42)
    argv = sandbox.build_argv("/tmp/repo", ["a.lean", "b.lean"])
    assert argv[:3] == ["lake", "env", "lean"]
    assert argv[3:] == ["a.lean", "b.lean"]
    assert sandbox.network_enforced is False


def test_parse_diagnostics() -> None:
    output = (
        "theorems/x.lean:12:3: error: unknown identifier 'foo'\n"
        "theorems/x.lean:14:1: warning: unused variable\n"
        "error: some global failure\n"
    )
    diagnostics = parse_diagnostics(output, default_file="fallback.lean")
    assert diagnostics[0].file == "theorems/x.lean"
    assert diagnostics[0].line == 12
    assert diagnostics[0].severity == "error"
    assert diagnostics[1].severity == "warning"
    assert diagnostics[2].file == "fallback.lean"


def test_select_compiler_prefers_docker(monkeypatch) -> None:
    docker = DockerSandbox(SandboxConfig())
    local = LocalSandbox()
    monkeypatch.setattr(DockerSandbox, "available", lambda self: True)
    monkeypatch.setattr(LocalSandbox, "available", lambda self: False)
    assert isinstance(select_compiler(prefer="auto"), DockerSandbox)


def test_select_compiler_raises_when_nothing_available(monkeypatch) -> None:
    monkeypatch.setattr(DockerSandbox, "available", lambda self: False)
    monkeypatch.setattr(LocalSandbox, "available", lambda self: False)
    with pytest.raises(SandboxUnavailable):
        select_compiler(prefer="auto")
    with pytest.raises(SandboxUnavailable):
        select_compiler(prefer="docker")


def test_sandbox_config_from_manifest() -> None:
    manifest = Manifest.from_dict(
        {
            "schema_version": "1.0",
            "project": {"name": "p", "joint_attribution": "J"},
            "lean": {"toolchain": "leanprover/lean4:v4.36.0", "mathlib_revision": "rev"},
            "paths": {"theorems_root": "theorems"},
            "collaboration": {"claim_timeout_hours": 2},
            "verifier": {"compile_timeout_seconds": 60, "memory_limit": "1g", "cpu_limit": 0.5,
                         "pids_limit": 32, "docker_image": "img:1"},
        }
    )
    config = SandboxConfig.from_manifest(manifest)
    assert config.timeout_seconds == 60
    assert config.memory_limit == "1g"
    assert config.cpu_limit == 0.5
    assert config.pids_limit == 32
    assert config.image == "img:1"


class FakeCompiler:
    network_enforced = True
    backend = "fake"

    def available(self) -> bool:
        return True

    def compile(self, repo_root, files, *, timeout=None, axiom_targets=None):
        audit = [
            {"file": path, "declaration": declaration, "axioms": [], "ok": True, "raw": "does not depend on any axioms"}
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


@pytest.fixture()
def minimal_repo(tmp_path):
    root = write_repo(tmp_path / "repo", {"lakefile.toml": 'name = "x"\n'}, manifest=manifest_text())
    init_git_repo(root)
    commit_all(root, "init")
    return root


def test_admission_kernel_skipped_when_strict_false(minimal_repo, monkeypatch) -> None:
    def unavailable(**kwargs):
        raise SandboxUnavailable("no backend")

    monkeypatch.setattr("rosettalean_verifier.admission.select_compiler", unavailable)
    pipeline = AdmissionPipeline.for_repo(
        minimal_repo,
        diff_text="",
        changed_files=["theorems/number_theory/x.lean"],
        strict=False,
    )
    stage = pipeline.stage_kernel()
    assert stage.status == "skip"


def test_admission_kernel_fails_when_strict_true(minimal_repo, monkeypatch) -> None:
    def unavailable(**kwargs):
        raise SandboxUnavailable("no backend")

    monkeypatch.setattr("rosettalean_verifier.admission.select_compiler", unavailable)
    (minimal_repo / "theorems" / "number_theory").mkdir(parents=True)
    (minimal_repo / "theorems" / "number_theory" / "x.lean").write_text("theorem x : True := trivial\n", encoding="utf-8")
    pipeline = AdmissionPipeline.for_repo(
        minimal_repo,
        diff_text=unified_diff(
            "theorems/number_theory/x.lean",
            "",
            "theorem x : True := trivial\n",
            old_path="/dev/null",
        ),
        strict=True,
    )
    stage = pipeline.stage_kernel()
    assert stage.status == "fail"
    assert stage.violations[0].rule == "sandbox_unavailable"


def test_admission_kernel_fails_when_local_backend_not_isolated(minimal_repo) -> None:
    local = LocalSandbox()
    (minimal_repo / "theorems" / "number_theory").mkdir(parents=True)
    (minimal_repo / "theorems" / "number_theory" / "x.lean").write_text("theorem x : True := trivial\n", encoding="utf-8")
    ctx = AdmissionContext(
        root=minimal_repo,
        manifest=Manifest.load(minimal_repo / "rosettalean.toml"),
        diff_text="",
        changed_files=["theorems/number_theory/x.lean"],
        strict=True,
        compiler=local,
    )
    stage = AdmissionPipeline(ctx).stage_kernel()
    assert stage.status == "fail"
    assert stage.violations[0].rule == "sandbox_not_isolated"


def test_admission_kernel_passes_with_isolated_compiler(minimal_repo) -> None:
    (minimal_repo / "theorems" / "number_theory").mkdir(parents=True)
    (minimal_repo / "theorems" / "number_theory" / "x.lean").write_text("theorem x : True := trivial\n", encoding="utf-8")
    ctx = AdmissionContext(
        root=minimal_repo,
        manifest=Manifest.load(minimal_repo / "rosettalean.toml"),
        diff_text="",
        changed_files=["theorems/number_theory/x.lean"],
        strict=True,
        compiler=FakeCompiler(),
    )
    stage = AdmissionPipeline(ctx).stage_kernel()
    assert stage.status == "pass"
    assert stage.details["network_enforced"] is True


def test_admission_diff_mode_rejects_sorry(minimal_repo) -> None:
    old = "theorem x : True := trivial\n"
    new = "theorem x : True := by\n  sorry\n"
    diff = unified_diff("theorems/number_theory/x.lean", old, new)
    report = run_admission(
        minimal_repo,
        diff_text=diff,
        strict=False,
        skip_compile=True,
        changed_files=["theorems/number_theory/x.lean"],
    )
    assert not report.ok
    preflight = report.stage("preflight")
    assert preflight is not None and preflight.status == "fail"


def test_admission_diff_mode_rejects_protected_path(minimal_repo) -> None:
    diff = (
        "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n"
        "--- a/.github/workflows/ci.yml\n"
        "+++ b/.github/workflows/ci.yml\n"
        "@@ -1 +1,2 @@\n"
        " name: ci\n"
        "+# evil\n"
    )
    report = run_admission(minimal_repo, diff_text=diff, strict=False, skip_compile=True)
    assert not report.ok
    stage = report.stage("path_policy")
    assert stage is not None and stage.status == "fail"


def test_admission_diff_mode_pins_statements(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text())
    lean_path = root / "theorems" / "number_theory" / "p.lean"
    lean_path.parent.mkdir(parents=True, exist_ok=True)
    lean_path.write_text(LEAN_MODULE, encoding="utf-8")
    init_git_repo(root)
    base = commit_all(root, "base")
    tampered = LEAN_MODULE.replace("∃ p, n < p ∧ p.Prime", "∃ p, n ≤ p ∧ p.Prime")
    lean_path.write_text(tampered, encoding="utf-8")
    diff = unified_diff("theorems/number_theory/p.lean", LEAN_MODULE, tampered)
    report = run_admission(
        root,
        diff_text=diff,
        base_rev=base,
        strict=False,
        skip_compile=True,
        changed_files=["theorems/number_theory/p.lean"],
    )
    assert not report.ok
    stage = report.stage("signature_pinning")
    assert stage is not None and stage.status == "fail"
    assert stage.violations[0].rule == "statement_tampered"


def test_admission_toolchain_mismatch(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {}, manifest=manifest_text(), toolchain="leanprover/lean4:v4.20.0")
    report = run_admission(root, strict=False, skip_compile=True)
    assert not report.ok
    assert report.stage("manifest").violations[0].rule == "toolchain_mismatch"


def test_compile_result_rendering() -> None:
    result = CompileResult(
        ok=False,
        exit_code=1,
        stdout="",
        stderr="",
        duration_s=1.5,
        diagnostics=[Diagnostic("a.lean", 1, 2, "error", "boom")],
        backend="docker",
        network_enforced=True,
    )
    assert "a.lean:1:2" in result.render()
    assert result.to_dict()["backend"] == "docker"


def test_build_extract_argv_uses_deps_root_and_preserves_security_flags(tmp_path) -> None:
    base_stage = tmp_path / "base_stage"
    base_stage.mkdir()
    deps_root = tmp_path / "deps_root"
    (deps_root / ".lake" / "packages").mkdir(parents=True)
    (deps_root / ".lake" / "build").mkdir(parents=True)
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    sandbox = DockerSandbox(SandboxConfig(image="rosettalean/verifier:test"))
    argv = sandbox.build_extract_argv(
        base_stage,
        ["_probe.lean"],
        out_dir=out_dir,
        deps_root=deps_root,
    )
    assert "--network=none" in argv
    assert "--read-only" in argv
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges" in argv
    assert f"{base_stage.resolve()}:/src:ro" in argv
    assert f"{(deps_root / '.lake' / 'packages').resolve()}:/deps/packages:ro" in argv
    assert f"{(deps_root / '.lake' / 'build').resolve()}:/deps/build:ro" in argv
    assert f"{out_dir.resolve()}:/out:rw" in argv


def test_extract_dag_tree_forwards_deps_root_to_run_extraction(tmp_path, monkeypatch) -> None:
    base_stage = tmp_path / "base_stage"
    base_stage.mkdir()
    deps_root = tmp_path / "deps_root"
    deps_root.mkdir()
    seen: dict[str, object] = {}

    sandbox = DockerSandbox(SandboxConfig(image="rosettalean/verifier:test"))

    def fake_run_extraction(
        self,
        repo_root,
        probes,
        *,
        meta_lib_dir=None,
        seed_outputs=None,
        allow_sorry=False,
        timeout=None,
        deps_root=None,
    ):
        seen["repo_root"] = repo_root
        seen["deps_root"] = deps_root
        dag_name = next(name for name in probes.values() for name in [name.split('/out/')[1].split('"')[0]])
        from rosettalean_verifier.sandbox import SandboxExtraction

        return SandboxExtraction(
            ok=True,
            report={"ok": True},
            outputs={dag_name: '{"nodes": []}'},
            stdout="",
            stderr="",
            duration_s=0.01,
        )

    monkeypatch.setattr(DockerSandbox, "run_extraction", fake_run_extraction)
    dag, _ = sandbox.extract_dag_tree(
        base_stage,
        "theorems/x.lean",
        "theorem x : True := trivial\n",
        "x",
        ["x"],
        deps_root=deps_root,
    )
    assert dag == {"nodes": []}
    assert seen["repo_root"] == base_stage
    assert seen["deps_root"] == deps_root
