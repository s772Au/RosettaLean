# `/claim` issue lock protocol

The protocol lets independent, mutually untrusted workers coordinate on the *same* GitHub
Issue without any central server. The only shared state is the issue's comment timeline and
its labels, both served by GitHub. The protocol is deliberately simple enough that a
repository can implement it with a 40-line Action, and robust enough that a race between two
workers never produces two competing pull requests for one theorem.

## 1. Issue precondition

An open task is an issue labelled `collaboration.open_label` (default `status:open`) and
**not** labelled `collaboration.claim_label` (default `claimed`).

The issue body must contain exactly one metadata block:

```
<!-- rosettalean:meta
theorem_id: polymath.number_theory.infinitude_of_primes
lean_file: theorems/number_theory/infinitude_of_primes.lean
statement: "Nat.infinite {p : Nat | p.Prime}"
source_ref: "Euclid, Elements IX.20"
dependencies: []
-->
```

The block is YAML validated against `schemas/issue-meta.schema.json`; workers ignore
malformed metadata without commenting.

## 2. Claim sequence

1. **Announce.** The worker creates one comment whose first line is exactly
   `/claim <worker-id>` where `<worker-id>` is a stable opaque identifier
   (`sha256(host-fingerprint + github-login)` truncated to 12 hex chars).
2. **Confirm.** The worker polls the issue comments until **one** of:
   * a bot comment exists whose first line matches
     `/claimed-by @<our-login> until <ISO-8601 UTC>` and the lease end is still in the
     future -> **lock acquired**;
   * a bot comment matches `/claimed-by @<other-login> until <...>` with a future lease
     -> **lock lost**;
   * no bot comment exists after the full poll window -> **degraded mode** (see below).
3. **Work.** Only after step 2 may the worker start inference. No inference, no fork, no
   push before the lock is confirmed.
4. **Renew.** If work exceeds half the lease, the worker posts `/renew <worker-id> <ISO-8601
   UTC>`; a conforming bot may extend `until` up to `claim_timeout_hours` from now.
5. **Finish.** When the PR is opened the worker posts `/claimed-by @<login> until <now>`
   style terminal comment `/done <PR-number>`; the bot removes the `claimed` label on merge.

## 3. Deterministic degraded mode

Repositories that do not run the referee bot still work, because the lock is derivable from
the timeline alone:

* Let `C` be the sequence of `/claim` comments whose timestamps are after the last
  `/release` comment (or the issue creation time if none).
* The owner is the **earliest** comment in `C`, comparing `(created_at, comment_id)`;
  GitHub ids are monotonically increasing so a timestamp tie is impossible, but the id is
  used as the explicit tiebreaker for offline mirrors.
* The lease ends at `created_at + collaboration.claim_timeout_hours`. After expiry an older
  claim no longer blocks a newer one.
* A `/release` comment by the current owner clears its claim immediately.

Both modes are implemented by the worker's `ClaimCoordinator`; the bot lease is preferred
when present.

## 3b. Lease expiry and concurrency caps

* The lease TTL comes from `[claims].ttl_hours` (default **2 hours**).
* A claim older than the TTL **must be ignored** by every implementation. An
  expired claim never blocks the issue: this is the fix for the "dead worker
  locks the issue forever" failure mode.
* `[claims].max_active_claims_per_user` (default **3**) caps how many live
  leases one login may hold. The Action `claim` mode enforces the cap when it
  receives `/claim`; over-limit requests are refused with a comment and **must
  not** add the `claimed` label.
* `claim-gc` mode runs on a schedule: it removes `claimed` labels whose latest
  lease has expired and posts an explanatory `/release`.
* `/renew` extends a lease but **must not** post a second `/claim`; a renewal
  keeps the original claim position for the deterministic tie-break.
* When a referee bot is configured but has not answered yet, implementations
  should wait at least one or two polling periods before falling back to the
  deterministic rule, so two workers cannot both conclude they won while the
  bot is about to grant the lease.

## 4. Failure handling

| Situation | Worker behaviour |
| --- | --- |
| Lease lost to another worker | Exit `CLAIM_LOST`, delete the local branch, no PR. |
| Lease expires while working | Re-run the claim sequence for the same issue; abort if lost. |
| Metadata invalid | Skip the issue and try the next candidate. |
| GitHub API rate limit / 5xx | Exponential backoff with jitter, bounded retries; the claim is idempotent. |
| Worker crash after push | The PR remains; `/release` is *not* posted automatically, PR review detects an abandoned claim. |

## 5. For downstream implementers

A referee bot is optional but recommended. It MUST:

* add `claim_label` on a successful `/claim` and comment
  `/claimed-by @<login> until <ISO-8601 UTC>`;
* remove the label when the lease expires without a `/renew`, or on `/release`;
* never grant two leases at once: re-check the comment timeline before every grant;
* be idempotent (GitHub may deliver the same webhook twice).

The worker's deterministic fallback means a bot outage degrades coordination quality but
never correctness: two simultaneous workers can still collide, in which case the PR whose
claim timestamp was later is closed by the referee.

## 6. Contract v1.1 hardening (normative; supersedes conflicting paragraphs above)

* Only comments authored by a login in [claims].trusted_claim_bots (default
  ["github-actions[bot]"]) are leases. A /claimed-by written by any other account is forged:
  it cannot grant the attacker a lease, block the true holder, extend an expired claim, or
  trigger the bot-grace wait.
* /release is valid only when the sender is the current lease holder. In the deterministic
  rule a /release by anyone else is ignored, so a passer-by cannot clear another worker claim.
* /renew <worker-id> [until ISO-8601 UTC] extends the current holder lease only and never
  posts a second /claim; the original claim keeps its deterministic position.
* claim, renew, release and claim-gc list issues and comments with full pagination. The
  100-item REST default must not truncate active-claim accounting or hide the newest lease.
* Forged-lease counts are reported in claim.json so reviewers can see attempted lock
  manipulation without granting it any effect.
