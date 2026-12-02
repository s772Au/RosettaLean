"""Declaration parsing and theorem statement pinning."""

from __future__ import annotations

from rosettalean_verifier.signature import (
    compare_signatures,
    parse_declarations,
    statement_digest,
)

BASE = """
import Mathlib.Data.Nat.Prime.Basic

namespace OpenPolymath.NumberTheory

/-- Helper lemma. -/
theorem exists_prime_gt (n : Nat) : ∃ p, n < p ∧ p.Prime := by
  obtain ⟨p, hpn, hp⟩ := Nat.exists_infinite_primes n
  exact ⟨p, hpn, hp⟩

theorem infinitude_of_primes : ∀ n : Nat, ∃ p, n < p ∧ p.Prime := by
  intro n
  exact exists_prime_gt n

end OpenPolymath.NumberTheory
"""


def test_declarations_are_namespace_qualified() -> None:
    declarations = {decl.name: decl for decl in parse_declarations(BASE)}
    assert "OpenPolymath.NumberTheory.exists_prime_gt" in declarations
    assert "OpenPolymath.NumberTheory.infinitude_of_primes" in declarations
    assert declarations["OpenPolymath.NumberTheory.exists_prime_gt"].kind == "theorem"


def test_signature_excludes_proof_body_and_terminator() -> None:
    decl = [d for d in parse_declarations(BASE) if d.name.endswith("exists_prime_gt")][0]
    assert ":=" not in decl.signature_tokens
    assert "obtain" not in decl.signature_tokens
    assert decl.signature_tokens[0] == "exists_prime_gt"
    assert decl.signature_tokens[-1] == "p.Prime"


def test_declaration_line_ranges_are_ordered() -> None:
    decls = parse_declarations(BASE)
    assert decls[0].line < decls[1].line
    assert decls[0].end_line <= decls[1].line
    assert decls[1].end_line <= len(BASE.splitlines())


def test_proof_only_change_is_allowed() -> None:
    head = BASE.replace("  obtain ⟨p, hpn, hp⟩ := Nat.exists_infinite_primes n\n  exact ⟨p, hpn, hp⟩",
                        "  exact Nat.exists_infinite_primes n")
    violations = compare_signatures(BASE, head, file="primes.lean")
    assert violations == []


def test_comment_and_whitespace_changes_are_allowed() -> None:
    head = BASE.replace("/-- Helper lemma. -/", "/-- Helper lemma (reworded). -/").replace(
        "theorem infinitude_of_primes : ∀ n : Nat, ∃ p, n < p ∧ p.Prime := by",
        "theorem infinitude_of_primes :\n    ∀ n : Nat, ∃ p, n < p ∧ p.Prime := by",
    )
    violations = compare_signatures(BASE, head, file="primes.lean")
    assert violations == []


def test_weakened_hypothesis_is_detected() -> None:
    head = BASE.replace("exists_prime_gt (n : Nat) : ∃ p, n < p ∧ p.Prime",
                        "exists_prime_gt (n : Nat) : ∃ p, n ≤ p ∧ p.Prime")
    violations = compare_signatures(BASE, head, file="primes.lean")
    assert [violation.rule for violation in violations] == ["statement_tampered"]
    assert violations[0].line > 0


def test_stronger_conclusion_is_detected() -> None:
    head = BASE.replace("infinitude_of_primes : ∀ n : Nat, ∃ p, n < p ∧ p.Prime",
                        "infinitude_of_primes : ∀ n : Nat, ∃ p, n < p ∧ p.Prime ∧ p ≠ 2")
    violations = compare_signatures(BASE, head, file="primes.lean")
    assert [violation.rule for violation in violations] == ["statement_tampered"]


def test_removed_declaration_is_detected() -> None:
    head = BASE.replace("theorem exists_prime_gt (n : Nat) : ∃ p, n < p ∧ p.Prime := by\n  obtain ⟨p, hpn, hp⟩ := Nat.exists_infinite_primes n\n  exact ⟨p, hpn, hp⟩\n", "")
    violations = compare_signatures(BASE, head, file="primes.lean")
    assert [violation.rule for violation in violations] == ["statement_removed"]


def test_added_declaration_is_allowed() -> None:
    head = BASE + "\ntheorem extra_helper : True := trivial\n"
    violations = compare_signatures(BASE, head, file="primes.lean")
    assert violations == []


def test_full_deletion_of_file_is_detected() -> None:
    violations = compare_signatures(BASE, "", file="primes.lean")
    assert {violation.rule for violation in violations} == {"statement_removed"}


def test_statement_digest_ignores_proof_body() -> None:
    head = BASE.replace("  exact ⟨p, hpn, hp⟩", "  exact Nat.exists_infinite_primes n")
    assert statement_digest(BASE) == statement_digest(head)


def test_statement_digest_changes_with_statement() -> None:
    head = BASE.replace("n < p ∧ p.Prime", "n ≤ p ∧ p.Prime")
    assert statement_digest(BASE) != statement_digest(head)


def test_example_does_not_participate_in_pinning() -> None:
    base = "example : True := trivial\n"
    head = "example : False := by contradiction\n"
    assert compare_signatures(base, head, file="x.lean") == []
