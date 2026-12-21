"""Regression tests for the built-in + configured protected-file overlay.

`spec/security.md` §2.3 promises that ordinary contributors may not modify the
built-in protected paths *plus* every glob in `collaboration.protected_files`.
An explicit `protected_files` list in a manifest must extend that policy, never
replace (weaken) the built-in set.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from rosettalean_verifier.admission import AdmissionContext, AdmissionPipeline
from rosettalean_verifier.manifest import DEFAULT_PROTECTED_PATTERNS, Manifest, ManifestError

from helpers import commit_all, init_git_repo, manifest_text, write_repo

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "action" / "scripts"

BUILTIN_PATHS = (
    ".github/workflows/evil.yml",
    "lakefile.toml",
    "lakefile.lean",
    "lake-manifest.json",
    "lean-toolchain",
    "rosettalean.toml",
)


def manifest_with_protected(patterns: list[str], *, maintainer: str | None = None) -> str:
    """A valid manifest whose protected_files entry is exactly *patterns*."""
    maintainers = [maintainer] if maintainer else ()
    base = manifest_text(maintainers=maintainers)
    start = base.index("protected_files = [")
    end = base.index("]", start) + 1
    return base[:start] + "protected_files = " + json.dumps(patterns) + base[end:]


def add_diff(path: str) -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        f"+++ b/{path}\n"
        "@@ -0,0 +1,2 @@\n"
        "+line one\n"
        "+line two\n"
    )


def path_stage(
    tmp_path: Path,
    patterns: list[str],
    path: str,
    *,
    maintainer: str | None = None,
    author: str = "mallory",
):
    manifest_text_value = manifest_with_protected(patterns, maintainer=maintainer)
    root = write_repo(
        tmp_path / "repo",
        {"lakefile.toml": 'name = "recheck"\n'},
        manifest=manifest_text_value,
    )
    manifest = Manifest.find(root)
    ctx = AdmissionContext(
        root=root.resolve(),
        manifest=manifest,
        diff_text=add_diff(path),
        author=author,
        author_is_maintainer=manifest.is_maintainer(author),
        strict=False,
        skip_compile=True,
    )
    return AdmissionPipeline(ctx).stage_path_policy()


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


def test_manifest_merges_configured_patterns_with_builtins_and_deduplicates(tmp_path: Path) -> None:
    manifest = Manifest.from_dict(
        {
            "schema_version": "1.0",
            "project": {"name": "recheck", "joint_attribution": "Recheck Collaboration"},
            "lean": {"toolchain": "leanprover/lean4:v4.36.0", "mathlib_revision": "v4.36.0"},
            "paths": {"theorems_root": "theorems"},
            "collaboration": {
                "claim_timeout_hours": 2,
                "protected_files": ["docs/**", ".github/**", "docs/**"],
            },
        }
    )
    assert manifest.protected_files == [*DEFAULT_PROTECTED_PATTERNS, "docs/**"]
    assert manifest.protected_files.count(".github/**") == 1
    assert manifest.protected_files.count("docs/**") == 1
    # The resolved policy (and its JSON projection) exposes the effective set.
    assert manifest.raw["collaboration"]["protected_files"] == manifest.protected_files
    assert json.loads(manifest.to_json())["collaboration"]["protected_files"] == manifest.protected_files


def test_schema_still_rejects_empty_or_malformed_protected_files() -> None:
    base = {
        "schema_version": "1.0",
        "project": {"name": "recheck", "joint_attribution": "Recheck Collaboration"},
        "lean": {"toolchain": "leanprover/lean4:v4.36.0", "mathlib_revision": "v4.36.0"},
        "paths": {"theorems_root": "theorems"},
        "collaboration": {"claim_timeout_hours": 2},
    }
    for bad in ([], "docs/**", [123]):
        data = json.loads(json.dumps(base))
        data["collaboration"]["protected_files"] = bad
        with pytest.raises(ManifestError):
            Manifest.from_dict(data)


@pytest.mark.parametrize("path", BUILTIN_PATHS)
def test_explicit_protected_files_cannot_weaken_builtin_paths(tmp_path: Path, path: str) -> None:
    stage = path_stage(tmp_path, ["docs/**"], path)
    assert stage.status == "fail", (path, stage.violations)
    assert [violation.rule for violation in stage.violations] == ["protected_file"]
    assert stage.violations[0].file == path


def test_configured_protected_glob_remains_enforced(tmp_path: Path) -> None:
    stage = path_stage(tmp_path, ["docs/**"], "docs/guide.md")
    assert stage.status == "fail"
    assert [violation.rule for violation in stage.violations] == ["protected_file"]
    assert "docs/**" in stage.violations[0].message


def test_overlay_does_not_duplicate_violations_for_overlapping_patterns(tmp_path: Path) -> None:
    stage = path_stage(tmp_path, [".github/**", "docs/**", ".github/**"], ".github/workflows/evil.yml")
    assert stage.status == "fail"
    assert [violation.rule for violation in stage.violations] == ["protected_file"]


def test_maintainer_is_still_exempt_from_the_merged_protected_set(tmp_path: Path) -> None:
    stage = path_stage(
        tmp_path,
        ["docs/**"],
        ".github/workflows/evil.yml",
        maintainer="alice",
        author="alice",
    )
    assert stage.status == "pass"
    assert stage.violations == []


def test_action_static_admission_applies_the_overlay(tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "repo",
        {"lakefile.toml": 'name = "recheck"\n'},
        manifest=manifest_with_protected(["docs/**"]),
    )
    init_git_repo(root)
    commit_all(root, "init")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    path = ".github/workflows/evil.yml"
    (report_dir / "change.diff").write_text(add_diff(path), encoding="utf-8")
    (report_dir / "changed-files.txt").write_text(path + "\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "static_admission.py")],
        cwd=str(root),
        env=_env(root, report_dir, IS_PR="true", BASE_SHA="HEAD", PR_AUTHOR="mallory"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    report = json.loads((report_dir / "static-admission.json").read_text(encoding="utf-8"))
    path_policy = next(stage for stage in report["stages"] if stage["name"] == "path_policy")
    assert path_policy["passed"] is False
    assert [violation["rule"] for violation in path_policy["violations"]] == ["protected_file"]
    assert report["ok"] is False
