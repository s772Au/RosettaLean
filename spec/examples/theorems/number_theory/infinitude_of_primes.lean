import Mathlib.Data.Nat.Prime.Basic
import Mathlib.Data.Nat.Prime.Infinite

open Nat

namespace OpenPolymath.NumberTheory

/-- Every natural number is bounded above by some prime. -/
theorem exists_prime_gt (n : Nat) : ∃ p, n < p ∧ p.Prime := by
  obtain ⟨p, hpn, hp⟩ := Nat.exists_infinite_primes n
  exact ⟨p, hpn, hp⟩

/-- Euclid's theorem: the primes are infinite. -/
theorem infinitude_of_primes : ∀ n : Nat, ∃ p, n < p ∧ p.Prime := by
  intro n
  exact exists_prime_gt n

end OpenPolymath.NumberTheory
