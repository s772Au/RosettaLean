---
name: "RosettaLean task"
about: "Claim a missing formal proof with the /claim protocol"
labels: ["status:open"]
---

<!-- rosettalean:meta
theorem_id: openpolymath.number_theory.infinitude_of_primes
lean_file: theorems/number_theory/infinitude_of_primes.lean
statement: "For every natural number n, there exists a prime p with n < p."
title: "Euclid's theorem: infinitely many primes"
domain: number_theory
source_ref: "Euclid, Elements IX.20; Hardy & Wright, An Introduction to the Theory of Numbers, Ch. II"
dependencies:
  - name: Nat.prime_def_lt
    layer: infrastructure
  - name: OpenPolymath.exists_prime_gt
    layer: project
-->

## Task

The paired module `theorems/number_theory/infinitude_of_primes.lean` currently ends with
`sorry`. Produce a complete Lean 4 proof against the pinned toolchain, then update the
paired `.md` narrative, the Proof DAG artifact and the generated contributor block.

## Acceptance

* `rosettalean-verify pr` passes in the repository's GitHub Action.
* No statement is altered: `theorem infinitude_of_primes ... : ...` keeps its exact signature.
* The paired narrative is regenerated from the extracted Proof DAG (no tactic-by-tactic dump).
