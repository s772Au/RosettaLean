"""Lean 4 metaprogramming package checks (build only when a toolchain exists)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LEAN_META = ROOT / "lean_meta"


def test_lean_meta_layout() -> None:
    for name in ("lakefile.toml", "lean-toolchain", "RosettaLeanMeta.lean", "README.md"):
        assert (LEAN_META / name).is_file(), name
    for name in ("Basic.lean", "Dag.lean", "Tree.lean", "TypeSig.lean"):
        assert (LEAN_META / "RosettaLeanMeta" / name).is_file(), name


def test_lean_commands_are_declared() -> None:
    dag = (LEAN_META / "RosettaLeanMeta" / "Dag.lean").read_text(encoding="utf-8")
    tree = (LEAN_META / "RosettaLeanMeta" / "Tree.lean").read_text(encoding="utf-8")
    assert "#rosettalean_dag" in dag
    assert "rosettaleanDagCmd" in dag
    assert "CommandElab" in dag
    assert "env.find?" in dag
    assert "exprSize" in dag
    assert "constantValue?" in dag
    assert "#rosettalean_tree" in tree
    assert "rosettaleanTreeCmd" in tree
    type_sig = (LEAN_META / "RosettaLeanMeta" / "TypeSig.lean").read_text(encoding="utf-8")
    assert "#rosettalean_type" in type_sig
    assert "rosettaleanTypeCmd" in type_sig
    assert "constantType" in type_sig
    assert "exprJson" in type_sig


def test_lakefile_declares_the_library() -> None:
    lakefile = (LEAN_META / "lakefile.toml").read_text(encoding="utf-8")
    assert 'name = "RosettaLeanMeta"' in lakefile
    assert "[[lean_lib]]" in lakefile


@pytest.mark.skipif(shutil.which("lake") is None, reason="Lean toolchain not installed")
def test_lean_package_builds_in_an_isolated_copy(tmp_path) -> None:
    had_cache = (LEAN_META / ".lake").exists()
    work = tmp_path / "lean_meta"
    shutil.copytree(
        LEAN_META,
        work,
        ignore=shutil.ignore_patterns(".lake", "__pycache__", "lake-manifest.json"),
    )
    process = subprocess.run(
        ["lake", "build"],
        cwd=str(work),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
    )
    assert process.returncode == 0, process.stdout[-4000:] + process.stderr[-4000:]
    # The source checkout must stay clean: build artifacts only in the temp copy.
    assert (LEAN_META / ".lake").exists() == had_cache
