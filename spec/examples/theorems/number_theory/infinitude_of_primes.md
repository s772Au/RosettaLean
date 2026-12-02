---
schema_version: "1.0"
id: openpolymath.number_theory.infinitude_of_primes
title: "Euclid's theorem: infinitely many primes"
domain: number_theory
lean_file: theorems/number_theory/infinitude_of_primes.lean
status: verified
source_ref: "Euclid, Elements IX.20; Hardy & Wright, An Introduction to the Theory of Numbers, Ch. II"
formal_statement: "∀ n : ℕ, ∃ p, n < p ∧ p.Prime"
dependencies:
  - name: Mathlib.Data.Nat.Prime.Infinite
    layer: infrastructure
    module: Mathlib.Data.Nat.Prime.Infinite
  - name: OpenPolymath.NumberTheory.exists_prime_gt
    layer: project
    kind: theorem
contributors:
  - name: "Ada Lovelace"
    handle: ada
    score: 12.4
  - name: "Grace Hopper"
    handle: grace
    score: 6.1
joint_attribution: "The OpenPolymath Collaboration"
trajectory_hash: "sha256:0000000000000000000000000000000000000000000000000000000000000000"
dag_hash: "sha256:1111111111111111111111111111111111111111111111111111111111111111"
created_at: "2026-01-01T00:00:00Z"
updated_at: "2026-02-01T00:00:00Z"
---

# Infinitely many primes

## Informal statement

For every natural number $n$ there is a prime $p$ strictly greater than $n$. Equivalently,
the set of primes is infinite: ${p in mathbb{N} : p 	ext{ prime}}$ has no upper bound.

## Proof idea

Euclid's argument is constructive but not efficiently computable: assume finitely many
primes $p_1,dots,p_k$, form $N = p_1cdots p_k + 1$ and observe that any prime divisor of
$N$ is new. The formal proof instead uses the library lemma that the primes are unbounded,
then instantiates it for the given bound.

<details>
<summary>Formal proof structure</summary>

* `OpenPolymath.NumberTheory.exists_prime_gt` (project lemma, 1 dependency) discharges the
  bounded case by `Nat.exists_infinite_primes` from Mathlib.
* `OpenPolymath.NumberTheory.infinitude_of_primes` is the exported target and simply
  `intro`s the bound and applies the helper.

</details>

## References

Euclid, *Elements*, Book IX, Proposition 20.
