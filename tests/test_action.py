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
        {"lakefile.toml": 'name = "x"\n', "lean-toolchain": "leanprover/lean4:v4.19.0\n"},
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
        "-leanprover/lean4:v4.19.0\n"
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
        {"lean-toolchain": "leanprover/lean4:v4.19.0\n"},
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
        "-leanprover/lean4:v4.19.0\n"
        "+leanprover/lean4:v4.19.1\n"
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
