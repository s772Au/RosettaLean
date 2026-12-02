"""The composite action scripts run as real subprocesses against a synthetic checkout."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from helpers import LEAN_MODULE_PROVED, commit_all, init_git_repo, manifest_text, unified_diff, write_repo

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "action" / "scripts"


def _env(repo: Path, report_dir: Path, **extra: str) -> dict[str, str]:
    env = dict(os.environ)
    env["GITHUB_WORKSPACE"] = str(repo)
    env["REPORT_DIR"] = str(report_dir)
    env["CONFIG"] = "rosettalean.toml"
    python_path = os.pathsep.join(
        str(ROOT / name) for name in ("verifier", "translator", "worker", "lean_meta")
    )
    env["PYTHONPATH"] = python_path + os.pathsep + env.get("PYTHONPATH", "")
    env.update(extra)
    return env


def _run(script: str, env: dict[str, str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script)],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


@pytest.fixture()
def pr_repo(tmp_path):
    root = write_repo(
        tmp_path / "repo",
        {
            "theorems/number_theory/primes.lean": LEAN_MODULE_PROVED,
            "theorems/number_theory/primes.md": "placeholder\n",
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(),
    )
    init_git_repo(root)
    base = commit_all(root, "base")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text("theorems/number_theory/primes.lean\n", encoding="utf-8")
    (report_dir / "change.diff").write_text(
        unified_diff("theorems/number_theory/primes.lean", LEAN_MODULE_PROVED, LEAN_MODULE_PROVED + "\n-- edited\n"),
        encoding="utf-8",
    )
    return root, report_dir, base


def test_static_admission_accepts_a_benign_diff(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {"lakefile.toml": 'name = "x"\n'}, manifest=manifest_text())
    init_git_repo(root)
    commit_all(root, "init")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "change.diff").write_text("", encoding="utf-8")
    proc = _run(
        "static_admission.py",
        _env(root, report_dir, IS_PR="true", BASE_SHA="HEAD", PR_AUTHOR="mallory"),
        cwd=root,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads((report_dir / "static-admission.json").read_text(encoding="utf-8"))
    assert report["ok"] is True
    assert all(stage["passed"] for stage in report["stages"])


def test_static_admission_blocks_sorry(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {"lakefile.toml": 'name = "x"\n'}, manifest=manifest_text())
    init_git_repo(root)
    commit_all(root, "init")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    diff = (
        "diff --git a/theorems/number_theory/x.lean b/theorems/number_theory/x.lean\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/theorems/number_theory/x.lean\n"
        "@@ -0,0 +1,2 @@\n"
        "+theorem x : True := by\n"
        "+  sorry\n"
    )
    (report_dir / "change.diff").write_text(diff, encoding="utf-8")
    proc = _run(
        "static_admission.py",
        _env(root, report_dir, IS_PR="true", BASE_SHA="HEAD", PR_AUTHOR="mallory"),
        cwd=root,
    )
    assert proc.returncode == 1
    assert "::error" in proc.stdout
    report = json.loads((report_dir / "static-admission.json").read_text(encoding="utf-8"))
    assert report["ok"] is False
    rules = {violation["rule"] for violation in report["violations"]}
    assert "sorry" in rules


def test_static_admission_blocks_protected_path(tmp_path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {"lakefile.toml": 'name = "x"\n', "lean-toolchain": "leanprover/lean4:v4.36.0\n"},
        manifest=manifest_text(),
    )
    init_git_repo(root)
    commit_all(root, "init")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    diff = (
        "diff --git a/lean-toolchain b/lean-toolchain\n"
        "--- a/lean-toolchain\n"
        "+++ b/lean-toolchain\n"
        "@@ -1 +1 @@\n"
        "-leanprover/lean4:v4.36.0\n"
        "+leanprover/lean4:v4.20.0\n"
    )
    (report_dir / "change.diff").write_text(diff, encoding="utf-8")
    proc = _run(
        "static_admission.py",
        _env(root, report_dir, IS_PR="true", BASE_SHA="HEAD", PR_AUTHOR="mallory"),
        cwd=root,
    )
    assert proc.returncode == 1
    report = json.loads((report_dir / "static-admission.json").read_text(encoding="utf-8"))
    assert "protected_file" in {violation["rule"] for violation in report["violations"]}


def test_static_admission_allows_maintainer(tmp_path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {"lean-toolchain": "leanprover/lean4:v4.36.0\n"},
        manifest=manifest_text(maintainers=["alice"]),
    )
    init_git_repo(root)
    commit_all(root, "init")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    diff = (
        "diff --git a/lean-toolchain b/lean-toolchain\n"
        "--- a/lean-toolchain\n"
        "+++ b/lean-toolchain\n"
        "@@ -1 +1 @@\n"
        "-leanprover/lean4:v4.36.0\n"
        "+leanprover/lean4:v4.36.1\n"
    )
    (report_dir / "change.diff").write_text(diff, encoding="utf-8")
    proc = _run(
        "static_admission.py",
        _env(root, report_dir, IS_PR="true", BASE_SHA="HEAD", PR_AUTHOR="alice"),
        cwd=root,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_kernel_check_skips_without_changed_modules(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {"lakefile.toml": 'name = "x"\n'}, manifest=manifest_text())
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text("docs/readme.md\n", encoding="utf-8")
    proc = _run("kernel_check.py", _env(root, report_dir, SANDBOX="local", ALLOW_LOCAL="false"), cwd=root)
    assert proc.returncode == 0
    report = json.loads((report_dir / "kernel.json").read_text(encoding="utf-8"))
    assert report["skipped"] is True


def test_kernel_check_refuses_local_backend_without_optin(tmp_path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/x.lean": "theorem x : True := trivial\n"},
        manifest=manifest_text(),
    )
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text("theorems/number_theory/x.lean\n", encoding="utf-8")
    proc = _run("kernel_check.py", _env(root, report_dir, SANDBOX="local", ALLOW_LOCAL="false"), cwd=root)
    assert proc.returncode == 1
    report = json.loads((report_dir / "kernel.json").read_text(encoding="utf-8"))
    assert report["ok"] is False


def test_kernel_check_detects_toolchain_mismatch(tmp_path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/x.lean": "theorem x : True := trivial\n"},
        manifest=manifest_text(),
        toolchain="leanprover/lean4:v4.20.0",
    )
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text("theorems/number_theory/x.lean\n", encoding="utf-8")
    proc = _run("kernel_check.py", _env(root, report_dir, SANDBOX="docker", ALLOW_LOCAL="false"), cwd=root)
    assert proc.returncode == 1
    report = json.loads((report_dir / "kernel.json").read_text(encoding="utf-8"))
    messages = " ".join(diagnostic["message"] for diagnostic in report["diagnostics"])
    assert "lean-toolchain" in messages


def test_attribution_script_produces_preview(pr_repo) -> None:
    root, report_dir, base = pr_repo
    proc = _run(
        "attribution.py",
        _env(root, report_dir, IS_PR="true", BASE_SHA=base, PR_AUTHOR="alice", EXTRACTOR_BACKEND="source"),
        cwd=root,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    attribution = json.loads((report_dir / "attribution.json").read_text(encoding="utf-8"))
    assert attribution["ok"] is True
    assert attribution["dag_hash"].startswith("sha256:")
    assert (report_dir / "dag.json").is_file()
    preview = (report_dir / "preview.md").read_text(encoding="utf-8")
    assert "contributor" in preview.lower()
    block = (report_dir / "contributor-block.md").read_text(encoding="utf-8")
    assert "## Contributors" in block


def test_combine_builds_admission_report(pr_repo) -> None:
    root, report_dir, base = pr_repo
    _run("static_admission.py", _env(root, report_dir, IS_PR="true", BASE_SHA=base, PR_AUTHOR="alice"), cwd=root)
    proc = _run("combine.py", _env(root, report_dir, IS_PR="true"), cwd=root)
    assert proc.returncode == 0
    report = json.loads((report_dir / "admission.json").read_text(encoding="utf-8"))
    assert "stages" in report
    assert report["stages"]["kernel_check"]["status"] == "missing"


def test_static_admission_rejects_git_index_symlink(tmp_path) -> None:
    root = write_repo(tmp_path / "repo", {"lakefile.toml": 'name = "x"\n'}, manifest=manifest_text())
    init_git_repo(root)
    from helpers import run_git

    import subprocess

    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=str(root),
        input="/etc/passwd",
        capture_output=True,
        text=True,
    )
    blob_sha = blob.stdout.strip()
    run_git(root, ["update-index", "--add", "--cacheinfo", f"120000,{blob_sha},theorems/link.lean"])
    run_git(root, ["update-index", "--add", "--cacheinfo", f"120000,{blob_sha},theorems/link.lean"])
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text("theorems/link.lean\n", encoding="utf-8")
    (report_dir / "change.diff").write_text("", encoding="utf-8")
    proc = _run(
        "static_admission.py",
        _env(root, report_dir, IS_PR="true", BASE_SHA="HEAD", PR_AUTHOR="mallory"),
        cwd=root,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    report = json.loads((report_dir / "static-admission.json").read_text(encoding="utf-8"))
    assert "symlink_path" in {violation["rule"] for violation in report["violations"]}


def test_kernel_check_fails_closed_on_non_whitelisted_sandbox(tmp_path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/x.lean": "theorem x : True := trivial\n"},
        manifest=manifest_text(),
    )
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text("theorems/number_theory/x.lean\n", encoding="utf-8")
    proc = _run(
        "kernel_check.py",
        _env(root, report_dir, SANDBOX="true", ALLOW_LOCAL="false"),
        cwd=root,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "unsupported sandbox value" in (proc.stdout + proc.stderr)
    report = json.loads((report_dir / "kernel.json").read_text(encoding="utf-8"))
    assert report["ok"] is False


def test_kernel_check_refuses_to_run_unknown_sandbox_before_anything_else(tmp_path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {"theorems/number_theory/x.lean": "theorem x : True := trivial\n"},
        manifest=manifest_text(),
    )
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text("theorems/number_theory/x.lean\n", encoding="utf-8")
    proc = _run(
        "kernel_check.py",
        _env(root, report_dir, SANDBOX="docker-ish", ALLOW_LOCAL="true"),
        cwd=root,
    )
    assert proc.returncode == 1
    assert "unsupported sandbox value" in proc.stdout + proc.stderr


def test_action_yml_exposes_contract_v1_interface() -> None:
    import yaml

    action = ROOT / "action" / "action.yml"
    data = yaml.safe_load(action.read_text(encoding="utf-8"))
    inputs = data["inputs"]
    assert set(inputs) >= {"mode", "sandbox", "allow-local", "config", "report-dir"}
    assert "verify" in inputs["mode"]["description"]
    assert "claim-gc" in inputs["mode"]["description"]
    assert "attribution-sync" in inputs["mode"]["description"]
    assert inputs["mode"]["default"] == "verify"
    for sandbox in ("docker", "auto", "local"):
        assert sandbox in inputs["sandbox"]["description"]
    assert inputs["sandbox"]["default"] == "docker"
    assert inputs["allow-local"]["default"] == "false"

    outputs = data["outputs"]
    for name in ("verdict", "checked", "sorry-count", "changed-paths"):
        assert name in outputs
        assert outputs[name]["value"] == "$" + "{{ steps.summarize.outputs." + name + " }}"

    steps = data["runs"]["steps"]
    ids = {step.get("id"): step for step in steps if step.get("id")}
    assert "validate" in ids
    assert ids["summarize"] is steps[-1]
    assert ids["summarize"]["if"] == "always()"
    assert "summarize.py" in ids["summarize"]["run"]

    # P1-02: the sandbox image must be built from the repository's toolchain pin
    # and the cache tag must be content-addressed.
    build_step = next(step for step in steps if "docker build" in str(step.get("run", "")))
    assert "--build-arg" in build_step["run"]
    assert "LEAN_TOOLCHAIN" in build_step["run"]
    assert "sandbox_image" in str(build_step.get("env", {}))

    kernel_step = ids["kernel"]
    assert kernel_step["env"]["SANDBOX"] == "$" + "{{ inputs.sandbox }}"
    assert kernel_step["env"]["ALLOW_LOCAL"] == "$" + "{{ inputs.allow-local }}"


def test_action_scripts_import_cleanly() -> None:
    import importlib.util

    for name in (
        "claim.py",
        "claim_gc.py",
        "attribution_sync.py",
        "summarize.py",
        "validate_inputs.py",
        "resolve_sandbox_image.py",
    ):
        path = SCRIPTS / name
        assert path.is_file(), name
        spec = importlib.util.spec_from_file_location(f"rosettalean_action_{path.stem}", path)
        module = importlib.util.module_from_spec(spec)
        assert module is not None
