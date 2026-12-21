"""Round-5 hardening regressions.

Covers the close-out changes that made the static admission stage fail closed:

* the tokenizer marks an unterminated interpolated string as `invalid` instead
  of silently swallowing the rest of the file (red-team P0: a hidden `axiom`);
* the independent text scanner in `textscan` cross-checks the token stream, so
  a future lexer regression is reported as `scanner_disagreement` rather than
  blinding every rule at once;
* `set_option warn.sorry false` / `warn.*` warning suppression is rejected;
* an `import` statement only consumes identifiers on its own line, so the next
  line cannot be swallowed by the import scan;
* the kernel `#print axioms` audit covers def/abbrev/instance/axiom/opaque, not
  only theorem/lemma declarations;
* `[verifier]` manifest extras extend the admission RuleSet everywhere the
  verifier, the pairs check, admission and the action evaluate rules.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from helpers import commit_all, init_git_repo, manifest_text, write_repo
from rosettalean_verifier import preflight, textscan
from rosettalean_verifier.cli import main as cli_main
from rosettalean_verifier.manifest import Manifest
from rosettalean_verifier.rules import RuleSet
from rosettalean_verifier.sandbox import auditable_declaration_count, axiom_targets_for_sources
from rosettalean_verifier.signature import audit_declarations, parse_declarations
from rosettalean_verifier.tokenize import tokenize

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "action" / "scripts"

UNTERMINATED = (
    "theorem t : True := by\n"
    '  let s := s!"{ 1 "\n'
    "  trivial\n"
    "axiom bad : False\n"
)


def rules_of(source: str, rule_set: RuleSet | None = None) -> set[str]:
    violations = preflight.scan_source("probe.lean", source, rule_set=rule_set or RuleSet())
    return {violation.rule for violation in violations}


def manifest_with(extra: str) -> str:
    """A valid manifest whose [verifier] table carries *extra* lines."""
    return manifest_text().replace("[verifier]\n", "[verifier]\n" + extra)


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


# ---------------------------------------------------------------------------
# Fail-closed lexing
# ---------------------------------------------------------------------------


def test_unterminated_interpolation_is_tokenized_as_invalid() -> None:
    tokens = tokenize(UNTERMINATED, include_comments=False)
    invalid = [token for token in tokens if token.kind == "invalid"]
    assert invalid, "the unterminated interpolation must not be swallowed as a string"
    assert 's!"{' in invalid[0].value


def test_unterminated_interpolation_hiding_an_axiom_is_rejected() -> None:
    rules = rules_of(UNTERMINATED)
    # The tail never reaches the token rules; the file is rejected because the
    # lexer says it cannot classify it, not because the hidden axiom was seen.
    assert "tokenizer_error" in rules
    assert "axiom" not in rules


def test_clean_sources_stay_quiet() -> None:
    source = '-- sorry is a word in a comment\ndef label : String := "axiom sorry"\ntheorem t : True := trivial\n'
    assert rules_of(source) == set()


RED2_CHAR_QUOTE_DESYNC = "def desync : String := s!\"{id '\"'}\"\n"


def test_original_red2_char_literal_desync_keeps_following_code_visible() -> None:
    # The exact P0 payload from the red-team report: a *terminated* valid
    # interpolation containing a char literal whose value is a double quote.
    # The old lexer treated that quote as a nested string and swallowed the tail.
    source = (
        "import Mathlib.Data.Nat.Prime.Basic\n\n"
        + RED2_CHAR_QUOTE_DESYNC
        + "\naxiom bogus : False\n\n"
        + "theorem anything_goes : False := bogus\n"
    )
    tokens = tokenize(source, include_comments=False)
    assert [token.value for token in tokens if token.kind == "char"] == ['\'"\'']  # '"'
    assert not [token for token in tokens if token.kind == "invalid"]
    rules = rules_of(source)
    assert "axiom" in rules
    assert "scanner_disagreement" not in rules
    assert "anything_goes" in {declaration.name for declaration in parse_declarations(source)}
    assert {"bogus", "anything_goes"} <= {declaration.name for declaration in audit_declarations(source)}


def test_original_red2_pair_injection_is_detected() -> None:
    # Variant 2: append the desync plus a hidden axiom/theorem to an already
    # verified pair. The whole added tail must be visible to static rules and
    # the kernel-audit target extraction, not only the unchanged base theorem.
    source = (
        "import Mathlib.Data.Nat.Prime.Basic\n\n"
        "namespace OpenPolymath.RecheckVerified\n\n"
        "theorem one_eq_one : 1 = 1 := rfl\n\n"
        "end OpenPolymath.RecheckVerified\n\n"
        "def desync2 : String := s!\"{id '\"'}\"\n"
        "axiom hidden_evil : False\n"
        "theorem hidden_false : False := hidden_evil\n"
    )
    tokens = tokenize(source, include_comments=False)
    assert not [token for token in tokens if token.kind == "invalid"]
    assert "axiom" in rules_of(source)
    assert "hidden_false" in {declaration.name for declaration in parse_declarations(source)}
    assert {"hidden_evil", "hidden_false"} <= {declaration.name for declaration in audit_declarations(source)}


def test_benign_original_desync_expression_is_not_rejected() -> None:
    assert rules_of(RED2_CHAR_QUOTE_DESYNC + "theorem ok : True := trivial\n") == set()


def test_warning_suppression_after_original_desync_is_rejected() -> None:
    source = RED2_CHAR_QUOTE_DESYNC + "set_option warn.sorry false\ntheorem t3 : False := by sorry\n"
    rules = rules_of(source)
    assert {"warning_suppression", "sorry"} <= rules


# ---------------------------------------------------------------------------
# Independent scanner cross-check
# ---------------------------------------------------------------------------


def test_masked_code_blanks_comments_literals_but_keeps_interpolation_code() -> None:
    masked = textscan.masked_code(
        '-- axiom in a comment\n'
        'theorem t : True := by\n'
        '  let label := "sorry"\n'
        '  let s := s!"literal { sorryAx True }"\n'
    )
    assert "axiom in a comment" not in masked
    assert "sorry" in masked  # the interpolation expression is code and is scanned
    words = [hit.word for hit in textscan.hazard_hits(masked)]
    assert "sorryAx" in words
    assert "axiom" not in words


def test_scanner_cross_check_catches_a_blind_tokenizer(monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulate the red-team lexer bug: the tokenizer returns nothing, so every
    # token rule is silent while the file still contains a hazardous word.
    monkeypatch.setattr(preflight, "tokenize", lambda source, include_comments=False: [])
    violations = preflight.scan_source("blind.lean", "axiom bad : False\n")
    disagreements = [violation for violation in violations if violation.rule == "scanner_disagreement"]
    assert disagreements, "a blind tokenizer must not be trusted"
    assert "axiom" in disagreements[0].message


def test_scanner_cross_check_is_quiet_when_the_rules_agree() -> None:
    rules = rules_of("axiom bad : False\n")
    assert "axiom" in rules
    assert "scanner_disagreement" not in rules


# ---------------------------------------------------------------------------
# Warning suppression
# ---------------------------------------------------------------------------


def test_warn_sorry_suppression_is_rejected() -> None:
    rules = rules_of("theorem t : True := by\n  set_option warn.sorry false\n  sorry\n")
    assert "warning_suppression" in rules
    assert "sorry" in rules


def test_other_warn_options_are_rejected() -> None:
    rules = rules_of("theorem t : True := by\n  set_option warn.unusedVariables false\n  trivial\n")
    assert "warning_suppression" in rules


# ---------------------------------------------------------------------------
# Import scoping
# ---------------------------------------------------------------------------


def test_import_does_not_swallow_the_following_line() -> None:
    # Regression: the import scan used to consume identifiers on later lines,
    # hiding the option (and any second import) written after the first import.
    rules = rules_of("import Mathlib\nset_option warn.sorry false\ntheorem t : True := by sorry\n")
    assert "warning_suppression" in rules


def test_forbidden_import_is_still_detected() -> None:
    rules = rules_of("import Lean\ntheorem t : True := trivial\n")
    assert "forbidden_import" in rules


# ---------------------------------------------------------------------------
# Kernel axiom-audit coverage
# ---------------------------------------------------------------------------

AUDIT_SOURCE = (
    "def bad : False := by sorry\n"
    "abbrev short : Nat := 0\n"
    "opaque secret : Nat\n"
    "axiom cheat : False\n"
    "instance namedInst : Inhabited Nat := ⟨0⟩\n"
    "theorem good : True := trivial\n"
)


def test_kernel_audit_covers_non_theorem_declarations() -> None:
    expected = {"bad", "short", "secret", "cheat", "namedInst", "good"}
    audited = {declaration.name for declaration in audit_declarations(AUDIT_SOURCE)}
    assert expected <= audited
    targets = axiom_targets_for_sources({"theorems/bad.lean": AUDIT_SOURCE})
    assert expected <= set(targets["theorems/bad.lean"])
    assert auditable_declaration_count(AUDIT_SOURCE) == len(targets["theorems/bad.lean"])


def test_theorem_only_signature_parser_is_unchanged() -> None:
    names = {declaration.name for declaration in parse_declarations(AUDIT_SOURCE)}
    assert names == {"good"}


# ---------------------------------------------------------------------------
# Manifest-driven rule sets
# ---------------------------------------------------------------------------


def test_manifest_rule_set_exposes_configured_extras(tmp_path: Path) -> None:
    manifest = manifest_with(
        'forbidden_identifiers = ["myCheat"]\n'
        'forbidden_namespaces = ["Evil"]\n'
        'forbidden_attributes = ["myAttr"]\n'
        'forbidden_import_prefixes = ["Unsafe"]\n'
        'shadowed_names = ["myNat"]\n'
        'disabled_rule_ids = ["resource_bomb_option"]\n'
    )
    root = write_repo(tmp_path / "repo", {"theorems/x.lean": "theorem x : True := trivial\n"}, manifest=manifest)
    rule_set = Manifest.find(root).rule_set()
    assert rule_set.extra_forbidden_identifiers == ("myCheat",)
    assert rule_set.extra_forbidden_namespaces == ("Evil",)
    assert rule_set.extra_forbidden_attributes == ("myAttr",)
    assert rule_set.extra_forbidden_import_prefixes == ("Unsafe",)
    assert rule_set.extra_shadowed_names == ("myNat",)
    assert rule_set.disabled_rule_ids == ("resource_bomb_option",)


def test_manifest_extras_are_enforced_by_preflight_scan(tmp_path: Path) -> None:
    manifest = manifest_with(
        'forbidden_identifiers = ["myCheat"]\n'
        'forbidden_namespaces = ["Evil"]\n'
        'forbidden_import_prefixes = ["Unsafe"]\n'
        'shadowed_names = ["myNat"]\n'
        'disabled_rule_ids = ["resource_bomb_option"]\n'
    )
    root = write_repo(tmp_path / "repo", {"theorems/x.lean": "theorem x : True := trivial\n"}, manifest=manifest)
    rule_set = Manifest.find(root).rule_set()
    identifier = {violation.rule for violation in preflight.scan_source("x.lean", "def myCheat : Nat := 0\n", rule_set=rule_set)}
    assert "custom_identifier_myCheat" in identifier
    namespace = {violation.rule for violation in preflight.scan_source("x.lean", "def x : Nat := Evil.run 0\n", rule_set=rule_set)}
    assert "custom_namespace_Evil" in namespace
    imported = {violation.rule for violation in preflight.scan_source("x.lean", "import Unsafe.Code\ntheorem t : True := trivial\n", rule_set=rule_set)}
    assert "forbidden_import" in imported
    shadowed = {violation.rule for violation in preflight.scan_source("x.lean", "def myNat : Type := Nat\n", rule_set=rule_set)}
    assert "shadowed_base_name" in shadowed
    # A disabled rule id is really disabled, and only that rule.
    expected_off = {violation.rule for violation in preflight.scan_source("x.lean", "set_option maxHeartbeats 999999\n", rule_set=rule_set)}
    assert "resource_bomb_option" not in expected_off


def test_cli_preflight_uses_the_manifest_rule_set(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    manifest = manifest_with('forbidden_identifiers = ["myCheat"]\n')
    root = write_repo(tmp_path / "repo", {"theorems/x.lean": "def myCheat : Nat := 0\n"}, manifest=manifest)
    target = root / "theorems" / "x.lean"
    assert cli_main(["preflight", str(target), "--root", str(root)]) == 2
    capsys.readouterr()
    clean = write_repo(tmp_path / "clean", {"theorems/x.lean": "def fine : Nat := 0\n"}, manifest=manifest_text())
    assert cli_main(["preflight", str(clean / "theorems" / "x.lean"), "--root", str(clean)]) == 0


def test_action_static_admission_enforces_manifest_extras(tmp_path: Path) -> None:
    manifest = manifest_with('forbidden_identifiers = ["myCheat"]\n')
    root = write_repo(tmp_path / "repo", {"lakefile.toml": 'name = "x"\n'}, manifest=manifest)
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
        "+def myCheat : Nat := 0\n"
        "+theorem x : True := trivial\n"
    )
    (report_dir / "change.diff").write_text(diff, encoding="utf-8")
    (report_dir / "changed-files.txt").write_text("theorems/number_theory/x.lean\n", encoding="utf-8")
    proc = _run(
        "static_admission.py",
        _env(root, report_dir, IS_PR="true", BASE_SHA="HEAD", PR_AUTHOR="mallory"),
        cwd=root,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    report = json.loads((report_dir / "static-admission.json").read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert "custom_identifier_myCheat" in {violation["rule"] for violation in report["violations"]}


def test_unterminated_plain_raw_and_interpolated_tails() -> None:
    for literal in ('"unfinished', 'r##"unfinished"#', 's!"text', 's!"{1}'):
        assert "tokenizer_error" in rules_of("def x := " + literal)
    for literal in ('"ok"', 'r##"ok"##', 's!"{1}"'):
        assert "tokenizer_error" not in rules_of("def x := " + literal)
