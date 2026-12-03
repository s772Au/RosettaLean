"""Shared fixtures for the RosettaLean test-suite."""

from __future__ import annotations

import base64
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


MANIFEST_TEMPLATE = """schema_version = "1.0"

[project]
name = "{project}"
joint_attribution = "{joint}"

[lean]
toolchain = "leanprover/lean4:v4.36.0"
mathlib_revision = "v4.36.0"

[paths]
theorems_root = "theorems"
trajectory_root = "trajectories"
dag_root = "dag"

[collaboration]
claim_timeout_hours = {claim_timeout}
maintainer_handles = [{maintainers}]
protected_files = [
  ".github/**",
  "lakefile.toml",
  "lakefile.lean",
  "lean-manifest.json",
  "lean-toolchain",
  "rosettalean.toml",
]

[claims]
ttl_hours = {claim_timeout}
max_active_claims_per_user = 3
trusted_claim_bots = ["github-actions[bot]"]

[rsi]
applies_to_labels = ["type:conjecture-rsi", "type:refactor-compress"]
compression_metric = "ast_statement_ratio"
min_compression_gain = 0.15
require_cross_branch_bridge = {cross_branch}
max_human_anchor_distance = 2
trivial_identity_policy = "fold"

[verifier]
compile_timeout_seconds = 120
memory_limit = "2g"
cpu_limit = 1.0

[worker]
poll_interval_seconds = 1
poll_timeout_seconds = 30
max_repair_rounds = 2
"""


def manifest_text(
    *,
    project: str = "openpolymath",
    joint: str = "The OpenPolymath Collaboration",
    claim_timeout: float = 2.0,
    maintainers: Iterable[str] = (),
    cross_branch: bool = False,
) -> str:
    joined = ", ".join(json.dumps(name) for name in maintainers)
    return MANIFEST_TEMPLATE.format(
        project=project,
        joint=joint,
        claim_timeout=claim_timeout,
        maintainers=joined,
        cross_branch="true" if cross_branch else "false",
    )


def write_repo(
    root: Path,
    files: dict[str, str],
    *,
    manifest: str | None = None,
    toolchain: str = "leanprover/lean4:v4.36.0",
) -> Path:
    """Create a synthetic downstream repository checkout."""
    root.mkdir(parents=True, exist_ok=True)
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    if manifest is not None:
        (root / "rosettalean.toml").write_text(manifest, encoding="utf-8")
    (root / "lean-toolchain").write_text(toolchain + "\n", encoding="utf-8")
    return root


def init_git_repo(path: Path, *, initial_branch: str = "main") -> None:
    run_git(path, ["init", "-q", "-b", initial_branch])
    run_git(path, ["config", "user.name", "Test Author"])
    run_git(path, ["config", "user.email", "test@example.com"])


def run_git(path: Path, args: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = dict(os.environ)
    merged.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"})
    if env:
        merged.update(env)
    process = subprocess.run(
        ["git", *args],
        cwd=str(path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=merged,
    )
    if process.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {process.stderr}")
    return process


def commit_all(
    path: Path,
    message: str,
    *,
    name: str = "Test Author",
    email: str = "test@example.com",
) -> str:
    run_git(path, ["add", "-A"])
    run_git(
        path,
        ["commit", "-q", "-m", message],
        env={
            "GIT_AUTHOR_NAME": name,
            "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name,
            "GIT_COMMITTER_EMAIL": email,
        },
    )
    return run_git(path, ["rev-parse", "HEAD"]).stdout.strip()


def clone_bare(working: Path, destination: Path) -> str:
    destination.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--quiet", "--bare", str(working), str(destination)],
        check=True,
        capture_output=True,
    )
    return destination.as_uri()


def unified_diff(
    path: str,
    old: str,
    new: str,
    *,
    old_path: str | None = None,
    new_path: str | None = None,
) -> str:
    """Build a minimal `git diff`-compatible patch for two texts."""
    import difflib

    old_path = old_path or f"a/{path}"
    new_path = new_path or f"b/{path}"
    lines = list(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=old_path,
            tofile=new_path,
            lineterm="\n",
        )
    )
    header = f"diff --git a/{path} b/{path}\n"
    return header + "".join(lines)


def issue_body(
    *,
    theorem_id: str = "openpolymath.number_theory.exists_prime_gt",
    lean_file: str = "theorems/number_theory/primes.lean",
    statement: str = "For every natural number n there is a prime p greater than n.",
    source_ref: str = "Euclid, Elements IX.20",
    title: str = "Infinitely many primes",
    lean_name: str | None = None,
    dependencies: list[str] | None = None,
) -> str:
    lean_line = f"lean_name: {lean_name}\n" if lean_name else ""
    dependency_lines = ""
    if dependencies:
        dependency_lines = "dependencies:\n" + "".join(f"  - name: {dep}\n    layer: infrastructure\n" for dep in dependencies)
    return (
        "<!-- rosettalean:meta\n"
        f"theorem_id: {theorem_id}\n"
        f"lean_file: {lean_file}\n"
        f'statement: "{statement}"\n'
        f"title: {title}\n"
        f"{lean_line}"
        f'source_ref: "{source_ref}"\n'
        f"{dependency_lines}"
        "-->\n\n"
        "Claim this task with the /claim protocol.\n"
    )


LEAN_MODULE = """import Mathlib.Data.Nat.Prime.Infinite

namespace OpenPolymath.NumberTheory

/-- Every natural number is bounded above by a prime. -/
theorem exists_prime_gt (n : Nat) : ∃ p, n < p ∧ p.Prime := by
  sorry

end OpenPolymath.NumberTheory
"""

LEAN_MODULE_PROVED = """import Mathlib.Data.Nat.Prime.Infinite

namespace OpenPolymath.NumberTheory

/-- Every natural number is bounded above by a prime. -/
theorem exists_prime_gt (n : Nat) : ∃ p, n < p ∧ p.Prime := by
  obtain ⟨p, hpn, hp⟩ := Nat.exists_infinite_primes n
  exact ⟨p, hpn, hp⟩

end OpenPolymath.NumberTheory
"""

DOC_PLACEHOLDER = """---
schema_version: "1.0"
id: openpolymath.number_theory.exists_prime_gt
lean_file: theorems/number_theory/primes.lean
status: open_sorry
source_ref: "Euclid, Elements IX.20"
dependencies: []
contributors:
  - name: "Ada Lovelace"
    handle: ada
    score: 1.0
joint_attribution: "The OpenPolymath Collaboration"
trajectory_hash: ""
dag_hash: ""
---

# Infinitely many primes

Placeholder narrative pending the formal proof.
"""


@dataclass
class RepoFixture:
    path: Path
    manifest: Any
    base_rev: str


def build_downstream_repo(tmp_path: Path, *, proved: bool = False) -> RepoFixture:
    from rosettalean_verifier.manifest import Manifest

    lean = LEAN_MODULE_PROVED if proved else LEAN_MODULE
    files = {
        "theorems/number_theory/primes.lean": lean,
        "theorems/number_theory/primes.md": DOC_PLACEHOLDER,
        "lakefile.toml": 'name = "openpolymath"\n',
        "lake-manifest.json": "{}\n",
    }
    root = write_repo(tmp_path / "repo", files, manifest=manifest_text(maintainers=["alice"]))
    init_git_repo(root)
    base_rev = commit_all(root, "initial")
    return RepoFixture(path=root, manifest=Manifest.load(root / "rosettalean.toml"), base_rev=base_rev)


__all__ = [
    "DOC_PLACEHOLDER",
    "LEAN_MODULE",
    "LEAN_MODULE_PROVED",
    "RepoFixture",
    "build_downstream_repo",
    "clone_bare",
    "commit_all",
    "init_git_repo",
    "issue_body",
    "manifest_text",
    "run_git",
    "unified_diff",
    "write_repo",
]
