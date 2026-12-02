"""Regression tests for every red-team P0 static-policy PoC.

Each test names the bypass technique from the audit report so a future refactor
cannot silently reopen it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rosettalean_verifier.diff import parse_diff, protected_file_violations, symlink_violations
from rosettalean_verifier.preflight import scan_source
from rosettalean_verifier.rules import RuleSet
from rosettalean_verifier.signature import compare_signatures

from helpers import manifest_text, write_repo

ROOT = Path(__file__).resolve().parents[1]


def rules(source: str) -> set[str]:
    return {violation.rule for violation in scan_source("x.lean", source)}


@pytest.mark.parametrize(
    "source,expected",
    [
        # P0-01 identifier obfuscation + interpolation + metaprogramming surface
        ("example : True := by admit\n", "admit"),
        ("def x := «sorryAx» Nat true\n", "sorryAx"),
        ("def x := _root_.sorryAx Nat true\n", "sorryAx"),
        ("def x := Nat.«sorryAx» Nat true\n", "sorryAx"),
        ('def s : String := s!"{sorryAx Nat true}"\n', "sorryAx"),
        ("@[command_elab Foo.bar] def x : Nat := 1\n", "attribute_extension"),
        ("@[term_elab Foo.bar] def y : Nat := 1\n", "attribute_extension"),
        ("@[tactic] def z : Nat := 1\n", "attribute_extension"),
        ("@[init] def i : Nat := 1\n", "attribute_extension"),
        ("@[macro] def m : Nat := 1\n", "attribute_extension"),
        ("@[implemented_by Foo.bar] def n : Nat := 1\n", "attribute_extension"),
        ("@[extern \"c\"] def e : Nat := 1\n", "attribute_extension"),
        ("@[csimp] theorem fast : True := trivial\n", "attribute_extension"),
        ("attribute [implemented_by Foo.bar] theorem t : True := trivial\n", "attribute_extension"),
        ("builtin_initialize x : Unit <- pure ()\n", "builtin_initialize"),
        ("import Lean\n", "forbidden_import"),
        ("import Lean.Elab.Command\n", "forbidden_import"),
        ("import Lean.Meta\n", "forbidden_import"),
        ("import Init.System.IO\n", "forbidden_import"),
        ("import Lake\n", "forbidden_import"),
        ("def Nat : Type := Unit\n", "shadowed_base_name"),
        ("def «Nat» : Type := Unit\n", "shadowed_base_name"),
        ("def «Prop» : Type := Unit\n", "shadowed_base_name"),
        # P0-02 declaration injection / statement rewrites
        ('notation "foo" => True\n', "notation_injection"),
        ('infixl:65 " ?? " => True\n', "notation_injection"),
        ('prefix:80 " ! " => True\n', "notation_injection"),
        ("include n\n", "include_injection"),
        ("variable (n : Nat)\n", "variable_injection"),
        ("attribute [local simp] Nat.succ\n", "attribute_command"),
    ],
)
def test_red_team_static_poc_is_rejected(source: str, expected: str) -> None:
    assert expected in rules(source), f"{expected} not detected in {source!r}"


def test_benign_lookalikes_are_not_rejected() -> None:
    for source in (
        "import Mathlib.Data.Nat.Prime.Basic\n",
        "@[simp] theorem t : True := trivial\n",
        "@[simp, norm_cast] theorem u : True := trivial\n",
        "theorem v (n : Nat) : n = n := rfl\n",
        "def f : Nat := 1\n",
        "theorem m : match 0 with | 0 => True | _ => True := by trivial\n",
    ):
        assert rules(source) == set(), source


def test_match_pipe_does_not_truncate_the_pinned_signature() -> None:
    base = "theorem m : match 0 with | 0 => True | _ => True := by trivial\n"
    tampered = "theorem m : match 0 with | 0 => True | _ => False := by trivial\n"
    violations = compare_signatures(base, tampered, file="x.lean")
    assert any(violation.rule == "statement_tampered" for violation in violations)
    # changing only the proof body behind that match is still allowed
    proof_only = "theorem m : match 0 with | 0 => True | _ => True := by simp\n"
    assert compare_signatures(base, proof_only, file="x.lean") == []


def test_open_sorry_rule_relaxation_only_disables_sorry() -> None:
    source = "theorem x : True := by\n  sorry -- TODO\n"
    relaxed = {violation.rule for violation in scan_source("x.lean", source, rule_set=RuleSet(disabled_rule_ids=("sorry",)))}
    assert "sorry" not in relaxed
    # dangerous constructs are still rejected under the relaxed ruleset
    hostile = "theorem x : True := by\n  native_decide\n"
    assert "native_decide" in {
        violation.rule
        for violation in scan_source("x.lean", hostile, rule_set=RuleSet(disabled_rule_ids=("sorry",)))
    }


def test_mode_only_change_still_touches_the_protected_file() -> None:
    diff = (
        "diff --git a/lakefile.toml b/lakefile.toml\n"
        "old mode 100644\n"
        "new mode 100755\n"
    )
    patches = parse_diff(diff)
    assert patches[0].touched_paths == ["lakefile.toml"]
    violations = protected_file_violations(patches, ["lakefile.toml"], author_is_maintainer=False)
    assert "protected_file" in {violation.rule for violation in violations}
    # maintainers may change modes on protected files
    assert protected_file_violations(patches, ["lakefile.toml"], author_is_maintainer=True) == []


def test_empty_file_mode_change_is_still_policy_checked() -> None:
    diff = (
        "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n"
        "old mode 100644\n"
        "new mode 100644\n"
    )
    violations = protected_file_violations(parse_diff(diff), [".github/**"], author_is_maintainer=False)
    assert "protected_file" in {violation.rule for violation in violations}


def test_symlink_diff_is_unconditionally_rejected() -> None:
    diff = (
        "diff --git a/theorems/x/y.lean b/theorems/x/y.lean\n"
        "new file mode 120000\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/theorems/x/y.lean\n"
        "@@ -0,0 +1 @@\n"
        "+/etc/passwd\n"
    )
    patches = parse_diff(diff)
    assert patches[0].symlink is True
    assert "symlink_path" in {violation.rule for violation in symlink_violations(patches)}
    # even a maintainer cannot merge a symlink
    violations = protected_file_violations(patches, ["lean-toolchain"], author_is_maintainer=True)
    assert "symlink_path" in {violation.rule for violation in violations}


def test_copy_from_diff_is_parsed_as_copy() -> None:
    diff = (
        "diff --git a/theorems/x/a.lean b/theorems/x/b.lean\n"
        "similarity index 100%\n"
        "copy from theorems/x/a.lean\n"
        "copy to theorems/x/b.lean\n"
    )
    patches = parse_diff(diff)
    assert patches[0].status == "copied"
    assert patches[0].old_path == "theorems/x/a.lean"
    assert patches[0].new_path == "theorems/x/b.lean"


def test_quoted_diff_paths_are_unquoted() -> None:
    diff = (
        'diff --git "a/theorems/x/a b.lean" "b/theorems/x/a b.lean"\n'
        "old mode 100644\n"
        "new mode 100755\n"
    )
    patches = parse_diff(diff)
    assert patches[0].touched_paths == ["theorems/x/a b.lean"]


def test_empty_new_protected_file_is_detected_without_hunks() -> None:
    # git emits no ---/+++ headers for an empty new file; the diff --git fallback
    # path is the only reason the protected-path policy can see it.
    diff = (
        "diff --git a/.github/workflows/empty.yml b/.github/workflows/empty.yml\n"
        "new file mode 100644\n"
        "index 0000000..e69de29\n"
    )
    patches = parse_diff(diff)
    assert patches[0].touched_paths == [".github/workflows/empty.yml"]
    violations = protected_file_violations(patches, [".github/**"], author_is_maintainer=False)
    assert "protected_file" in {violation.rule for violation in violations}
