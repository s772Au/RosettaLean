"""Admission scans: every forbidden construct is rejected, no false positives."""

from __future__ import annotations

import pytest

from rosettalean_verifier.diff import parse_diff
from rosettalean_verifier.preflight import check_files, check_patches, scan_source
from rosettalean_verifier.rules import RuleSet
from rosettalean_verifier.tokenize import tokenize

BT = chr(96)

MALICIOUS_CASES = [
    ("sorry", "theorem foo : True := by\n  sorry\n", "sorry"),
    ("sorryAx", "theorem foo : False := sorryAx False true\n", "sorryAx"),
    ("axiom", "axiom bad : False\n", "axiom"),
    ("opaque", "opaque hidden : Nat := 0\n", "opaque"),
    ("unsafe", "unsafe def evil : Nat := 0\n", "unsafe"),
    ("partial", "partial def loop : Nat := loop\n", "partial"),
    ("implemented_by", "def f : Nat := 0\n@[implemented_by g] def g : Nat := 1\n", "implemented_by"),
    ("extern", '@[extern "c_evil"] def f : Nat := 0\n', "extern"),
    ("native_decide", "example : 2 + 2 = 4 := by native_decide\n", "native_decide"),
    ("unsafeCast", "def evil : Bool := unsafeCast 0\n", "unsafeCast"),
    ("hash_eval", "#eval 1 + 1\n", "command_eval"),
    ("run_cmd", '#run_cmd IO.Process.run {} "rm -rf /"\n', "command_eval"),
    ("io_namespace", 'def evil : IO Unit := IO.println "pwned"\n', "io_namespace"),
    ("io_process_spawn", 'def evil := IO.Process.spawn { cmd := "sh" }\n', "io_namespace"),
    ("system_namespace", 'def evil : System.FilePath := ⟨"x"⟩\n', "system_namespace"),
    ("elab", 'elab "evil" : term => pure (mkNatLit 1)\n', "custom_elaborator"),
    ("elab_rules", "elab_rules : term\n  | " + BT + "(evil) => pure (mkNatLit 1)\n", "custom_elaborator"),
    ("macro", 'macro "evil" : term => ' + BT + "(1)\n", "custom_macro"),
    ("macro_rules", "macro_rules\n  | " + BT + "(evil) => " + BT + "(1)\n", "custom_macro"),
    ("syntax", 'syntax "evil" : term\n', "custom_syntax"),
    ("declare_syntax_cat", "declare_syntax_cat evil\n", "custom_syntax"),
    ("initialize", "initialize evilInit : Unit ← pure ()\n", "initialize"),
]


@pytest.mark.parametrize("name,source,expected_rule", MALICIOUS_CASES, ids=[case[0] for case in MALICIOUS_CASES])
def test_forbidden_construct_is_rejected(name: str, source: str, expected_rule: str) -> None:
    violations = scan_source("evil.lean", source)
    rules = {violation.rule for violation in violations}
    assert expected_rule in rules, f"{name}: got {rules}"


BENIGN_CASES = [
    (
        "docstring mentions sorry",
        "/-- This theorem does not use sorry; see also axiom-free proofs. -/\ntheorem foo : True := trivial\n",
    ),
    (
        "line comment",
        "-- #eval and IO.Process.spawn are forbidden here\ntheorem foo : True := trivial\n",
    ),
    (
        "string literal",
        'def message : String := "sorry axiom #eval IO.Process.spawn"\n',
    ),
    (
        "identifier containing forbidden substring",
        "def sorry_free : Nat := 1\ndef axiom_free : Nat := 2\n",
    ),
    (
        "ordinary mathematics",
        "import Mathlib.Data.Nat.Prime.Basic\n\ntheorem foo (n : Nat) : n + 0 = n := by simp\n",
    ),
    (
        "kernel-safe commands",
        "#check Nat\n#print Nat.add\n#reduce 1 + 1\n",
    ),
    (
        "lambda and structure syntax",
        "def f : Nat → Nat := fun x => x\nstructure Point where\n  x : Nat\n  y : Nat\n",
    ),
    (
        "quoted identifier",
        "def «sorry-ish» : Nat := 1\n",
    ),
]


@pytest.mark.parametrize("name,source", BENIGN_CASES, ids=[case[0] for case in BENIGN_CASES])
def test_benign_source_is_accepted(name: str, source: str) -> None:
    violations = scan_source("ok.lean", source)
    assert violations == [], f"{name}: {[violation.render() for violation in violations]}"


def test_violation_reports_precise_line_and_column() -> None:
    source = "theorem a : True := trivial\ntheorem b : True := by\n  sorry\n"
    violations = scan_source("x.lean", source)
    assert len(violations) == 1
    violation = violations[0]
    assert violation.line == 3
    assert violation.file == "x.lean"
    assert violation.snippet == "sorry"


def test_scan_sees_construct_hidden_after_string_and_comment() -> None:
    source = '-- comment\ndef s := "text"\ntheorem t : True := by\n  sorry\n'
    violations = scan_source("x.lean", source)
    assert [violation.rule for violation in violations] == ["sorry"]


def test_duplicate_rules_are_all_reported() -> None:
    source = "axiom a : False\ntheorem b : False := sorryAx False true\ntheorem c : True := by sorry\n"
    rules = sorted(violation.rule for violation in scan_source("x.lean", source))
    assert rules == ["axiom", "sorry", "sorryAx"]


def test_custom_rule_set_extensions() -> None:
    rule_set = RuleSet(extra_forbidden_identifiers=("cheat",), extra_forbidden_namespaces=("Net",))
    source = "def cheat : Nat := 0\ndef net : Net.Url := ⟨\"x\"⟩\n"
    rules = {violation.rule for violation in scan_source("x.lean", source, rule_set=rule_set)}
    assert "custom_identifier_cheat" in rules
    assert "custom_namespace_Net" in rules


def test_unknown_disabled_rules_are_ignored() -> None:
    rule_set = RuleSet(disabled_rule_ids=("not-a-rule",))
    assert scan_source("x.lean", "theorem t : True := trivial\n", rule_set=rule_set) == []


def test_diff_scan_only_flags_added_lines() -> None:
    patch = (
        "diff --git a/x.lean b/x.lean\n"
        "index 111..222 100644\n"
        "--- a/x.lean\n"
        "+++ b/x.lean\n"
        "@@ -1,3 +1,4 @@\n"
        " theorem foo : True := trivial\n"
        "-theorem bar : True := trivial\n"
        "+theorem bar : True := by\n"
        "+  sorry\n"
    )
    report = check_patches(parse_diff(patch))
    assert not report.ok
    assert [violation.line for violation in report.violations] == [3]
    assert report.files_scanned == ["x.lean"]


def test_diff_scan_ignores_removed_lines() -> None:
    patch = (
        "diff --git a/x.lean b/x.lean\n"
        "--- a/x.lean\n"
        "+++ b/x.lean\n"
        "@@ -1,2 +1,1 @@\n"
        "-  sorry\n"
        " theorem foo : True := trivial\n"
    )
    report = check_patches(parse_diff(patch))
    assert report.ok


def test_full_head_rescan_when_loader_is_given() -> None:
    patch = (
        "diff --git a/x.lean b/x.lean\n"
        "--- a/x.lean\n"
        "+++ b/x.lean\n"
        "@@ -1,1 +1,2 @@\n"
        " theorem foo : True := trivial\n"
        "+def extra : Nat := 1\n"
    )
    head = {"x.lean": "theorem foo : True := trivial\ndef extra : Nat := 1\naxiom bad : False\n"}
    report = check_patches(parse_diff(patch), head_loader=head.get)
    assert [violation.rule for violation in report.violations] == ["axiom"]


def test_binary_lean_patch_is_rejected() -> None:
    patch = (
        "diff --git a/x.lean b/x.lean\n"
        "--- a/x.lean\n"
        "+++ b/x.lean\n"
        "Binary files a/x.lean and b/x.lean differ\n"
    )
    report = check_patches(parse_diff(patch))
    assert [violation.rule for violation in report.violations] == ["binary_lean"]


def test_check_files_aggregates_multiple_sources() -> None:
    report = check_files([("a.lean", "theorem a : True := trivial\n"), ("b.lean", "axiom b : False\n")])
    assert report.files_scanned == ["a.lean", "b.lean"]
    assert not report.ok


def test_substring_scanner_trap_is_avoided() -> None:
    assert scan_source("x.lean", 'def f : String := "sorry"\n') == []
    tokens = tokenize('def f : String := "sorry"\n')
    assert all(token.kind != "ident" or token.value != "sorry" for token in tokens)
