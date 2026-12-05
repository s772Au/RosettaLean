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
        "comment.py",
    ):
        path = SCRIPTS / name
        assert path.is_file(), name
        spec = importlib.util.spec_from_file_location(f"rosettalean_action_{path.stem}", path)
        module = importlib.util.module_from_spec(spec)
        assert module is not None


def test_action_yml_passes_pr_context_and_guards_host_lake_build() -> None:
    import yaml

    action = ROOT / "action" / "action.yml"
    data = yaml.safe_load(action.read_text(encoding="utf-8"))
    steps = data["runs"]["steps"]
    ids = {step.get("id"): step for step in steps if step.get("id")}

    attr_env = ids["attribution"]["env"]
    assert attr_env["IS_PR"] == "${{ steps.diff.outputs.is_pr }}"
    assert attr_env["PR_AUTHOR"] == "${{ github.event.pull_request.user.login }}"

    combine_env = ids["combine"]["env"]
    assert combine_env["IS_PR"] == "${{ steps.diff.outputs.is_pr }}"

    comment_step = next(step for step in steps if "comment.py" in str(step.get("run", "")))
    assert comment_step["env"]["GITHUB_API_URL"] == "${{ github.api_url }}"

    warm_step = ids["warm-build"]
    warm_if = str(warm_step["if"])
    assert "github.event_name != 'pull_request'" in warm_if
    assert "github.event_name != 'pull_request_target'" in warm_if
    assert "steps.diff.outputs.is_pr != 'true'" in warm_if
    assert "exit 1" in str(warm_step["run"])

    for step_name in (
        "Resolve pinned toolchain and sandbox image tag",
        "Restore Lake cache",
        "Install pinned Lean toolchain",
        "Ensure cached elan is on PATH",
        "Fetch Mathlib cache on miss",
        "Normalise Lake cache permissions for the sandbox user",
        "Build verifier sandbox image",
    ):
        step = next(step for step in steps if step.get("name") == step_name)
        assert "steps.validate.outputs.mode == 'attribution-sync'" in str(step.get("if", "")), step_name

    sync_env = ids["attribution_sync"]["env"]
    for key in ("IMAGE", "EXTRACTOR_BACKEND", "TOKEN", "GITHUB_REPOSITORY", "GITHUB_API_URL"):
        assert key in sync_env, key


def test_pr_attribution_preview_and_comment_end_to_end(tmp_path) -> None:
    from helpers import DOC_PLACEHOLDER, LEAN_MODULE
    from test_action_modes import MockGitHub

    base_doc = DOC_PLACEHOLDER.replace("openpolymath.number_theory.exists_prime_gt", "openpolymath.number_theory.primes")
    verified_doc = (
        base_doc.replace("status: open_sorry", "status: verified")
        .replace('trajectory_hash: ""', 'trajectory_hash: "sha256:' + "0" * 64 + '"')
    )
    root = write_repo(
        tmp_path / "repo",
        {
            "theorems/number_theory/primes.lean": LEAN_MODULE,
            "theorems/number_theory/primes.md": base_doc,
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(),
    )
    init_git_repo(root)
    base = commit_all(root, "base")
    (root / "theorems/number_theory/primes.lean").write_text(LEAN_MODULE_PROVED, encoding="utf-8")
    (root / "theorems/number_theory/primes.md").write_text(verified_doc, encoding="utf-8")
    commit_all(root, "close theorem", name="Alice", email="alice@example.com")

    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text(
        "theorems/number_theory/primes.lean\ntheorems/number_theory/primes.md\n",
        encoding="utf-8",
    )
    (report_dir / "change.diff").write_text(
        unified_diff("theorems/number_theory/primes.lean", LEAN_MODULE, LEAN_MODULE_PROVED)
        + unified_diff("theorems/number_theory/primes.md", base_doc, verified_doc),
        encoding="utf-8",
    )

    proc = _run(
        "static_admission.py",
        _env(root, report_dir, IS_PR="true", BASE_SHA=base, PR_AUTHOR="alice"),
        cwd=root,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    proc = _run(
        "attribution.py",
        _env(root, report_dir, IS_PR="true", BASE_SHA=base, PR_AUTHOR="alice", EXTRACTOR_BACKEND="source"),
        cwd=root,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    attribution = json.loads((report_dir / "attribution.json").read_text(encoding="utf-8"))
    assert attribution["pr"] is True
    assert attribution["targets"] == ["theorems/number_theory/primes.lean"]
    assert (report_dir / "preview.md").is_file()

    with MockGitHub() as gh:
        gh.add_issue(5, labels=["status:open"])
        comment_env = _env(
            root,
            report_dir,
            TOKEN="test-token",
            REPOSITORY="OpenPolymath/openpolymath",
            PR_NUMBER="5",
            MODE="post",
            GITHUB_API_URL=gh.api_url,
        )
        proc = _run("comment.py", comment_env, cwd=root)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "created attribution preview comment" in proc.stdout
        assert len(gh.comments(5)) == 1
        assert "<!-- rosettalean:attribution-preview -->" in gh.comments(5)[0]["body"]

        # Running comment.py a second time updates the existing comment rather than duplicating.
        proc = _run("comment.py", comment_env, cwd=root)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "updated attribution preview comment" in proc.stdout
        assert len(gh.comments(5)) == 1

    proc = _run("combine.py", _env(root, report_dir, IS_PR="true"), cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    combined = json.loads((report_dir / "admission.json").read_text(encoding="utf-8"))
    assert combined["pr"] is True
    assert combined["artifacts"]["preview"] is not None


def test_static_admission_rejects_malicious_imported_helper(tmp_path) -> None:
    helper_src = "import Mathlib\n#eval IO.println \"pwned\"\ndef helperVal : Nat := 1\n"
    target_src = (
        "import Mathlib\n"
        "import theorems.number_theory.helper\n"
        "theorem t : helperVal = 1 := rfl\n"
    )
    root = write_repo(
        tmp_path / "repo",
        {
            "lakefile.toml": 'name = "x"\n',
            "theorems/number_theory/helper.lean": helper_src,
            "theorems/number_theory/helper.md": "placeholder\n",
            "theorems/number_theory/target.lean": target_src,
            "theorems/number_theory/target.md": "placeholder\n",
        },
        manifest=manifest_text(),
    )
    init_git_repo(root)
    base = commit_all(root, "base")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    diff = unified_diff("theorems/number_theory/helper.lean", "", helper_src, old_path="/dev/null") + unified_diff(
        "theorems/number_theory/target.lean", "", target_src, old_path="/dev/null"
    )
    (report_dir / "change.diff").write_text(diff, encoding="utf-8")
    (report_dir / "changed-files.txt").write_text(
        "theorems/number_theory/helper.lean\ntheorems/number_theory/target.lean\n", encoding="utf-8"
    )
    proc = _run(
        "static_admission.py",
        _env(root, report_dir, IS_PR="true", BASE_SHA=base, PR_AUTHOR="mallory"),
        cwd=root,
    )
    assert proc.returncode == 1
    report = json.loads((report_dir / "static-admission.json").read_text(encoding="utf-8"))
    assert any(v["file"] == "theorems/number_theory/helper.lean" for v in report["violations"])


def test_attribution_refactor_compress_single_domain_enforces_gain_not_bridge(tmp_path) -> None:
    from helpers import DOC_PLACEHOLDER

    lean_path = "theorems/seed_inequalities/amgm.lean"
    doc_path = "theorems/seed_inequalities/amgm.md"
    verified_doc = (
        DOC_PLACEHOLDER.replace("openpolymath.number_theory.exists_prime_gt", "openpolymath.seed_inequalities.amgm")
        .replace("domain: number_theory", "domain: seed_inequalities")
        .replace("theorems/number_theory/primes.lean", lean_path)
        .replace("status: open_sorry", "status: verified")
        .replace('trajectory_hash: ""', 'trajectory_hash: "sha256:' + "0" * 64 + '"')
    )
    base_lean = (
        "import Mathlib\n"
        "namespace OpenPolymath.SeedInequalities\n"
        "theorem amgm_demo (x y : Nat) : x + y = y + x := by\n"
        "  have h1 : x + y = y + x := Nat.add_comm x y\n"
        "  have h2 : x + y = y + x := h1\n"
        "  have h3 : x + y = y + x := h2\n"
        "  exact h3\n"
        "end OpenPolymath.SeedInequalities\n"
    )
    compressed_lean = (
        "import Mathlib\n"
        "namespace OpenPolymath.SeedInequalities\n"
        "theorem amgm_demo (x y : Nat) : x + y = y + x := Nat.add_comm x y\n"
        "end OpenPolymath.SeedInequalities\n"
    )
    root = write_repo(
        tmp_path / "repo",
        {
            lean_path: base_lean,
            doc_path: verified_doc,
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(cross_branch=True),
    )
    init_git_repo(root)
    base = commit_all(root, "verified base")
    (root / lean_path).write_text(compressed_lean, encoding="utf-8")
    (root / doc_path).write_text(verified_doc + "\nCompressed.\n", encoding="utf-8")
    commit_all(root, "compressed refactor")

    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text(f"{lean_path}\n{doc_path}\n", encoding="utf-8")
    (report_dir / "change.diff").write_text(unified_diff(lean_path, base_lean, compressed_lean), encoding="utf-8")

    proc = _run(
        "attribution.py",
        _env(
            root,
            report_dir,
            IS_PR="true",
            BASE_SHA=base,
            PR_AUTHOR="alice",
            EXTRACTOR_BACKEND="source",
            PR_LABELS='["task:refactor-compress"]',
        ),
        cwd=root,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads((report_dir / "attribution.json").read_text(encoding="utf-8"))
    assert report["ok"] is True
    assert report["rsi"]["ok"] is True
    assert report["rsi"]["details"]["gates"]["compression_gain"]["status"] == "passed"
    assert report["rsi"]["details"]["gates"]["cross_branch_bridge"]["status"] == "informational"
    assert report["rsi"]["details"]["gates"]["cross_branch_bridge"]["scope"] == "refactor_single_branch"

    # When compression gain is below min_compression_gain (0.15), task:refactor-compress fails.
    uncompressed_lean = base_lean + "\n-- comment only\n"
    (root / lean_path).write_text(uncompressed_lean, encoding="utf-8")
    (report_dir / "change.diff").write_text(unified_diff(lean_path, base_lean, uncompressed_lean), encoding="utf-8")
    proc_fail = _run(
        "attribution.py",
        _env(
            root,
            report_dir,
            IS_PR="true",
            BASE_SHA=base,
            PR_AUTHOR="alice",
            EXTRACTOR_BACKEND="source",
            PR_LABELS='["task:refactor-compress"]',
        ),
        cwd=root,
    )
    assert proc_fail.returncode == 1, proc_fail.stdout + proc_fail.stderr
    fail_report = json.loads((report_dir / "attribution.json").read_text(encoding="utf-8"))
    assert fail_report["ok"] is False
    assert [v["rule"] for v in fail_report["rsi"]["violations"]] == ["compression_gain"]
