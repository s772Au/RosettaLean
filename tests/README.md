# tests

`pytest` suite for the whole monorepo. It runs **without network access, without
Docker and without a Lean toolchain** (the Lean build test skips itself when `lake`
is absent).

```bash
pytest -q                 # 483 tests (Lean and symlink checks require platform support); ~6min on a loaded Windows host
pytest tests/test_preflight.py -q -k forbidden
```

## Coverage map

| File | What it proves |
| --- | --- |
| `test_tokenizer.py` | comments/strings/raw strings/char literals/dotted names are lexed correctly, so the admission rules cannot be fooled by look-alikes |
| `test_preflight.py` | the complete malicious-construct matrix (sorry, sorryAx, axiom, opaque, unsafe, partial, implemented_by, extern, native_decide, unsafeCast, #eval, #run_cmd, IO., System., elab, macro, syntax, initialize) is rejected; comments/strings/identifiers containing those words are not |
| `test_diff_policy.py` | unified-diff parsing (add/remove/rename/delete/binary/quoted paths), protected-path policy including renames and deletions, path traversal, case tricks |
| `test_signature.py` | declarations parse with namespace scopes; theorem statements are pinned (hypothesis weakening, conclusion strengthening, deletion) while proof-body and comment changes are allowed |
| `test_pairs.py` | paired lean/markdown conformance: schema, id/lean_file consistency, sorted contributors, verified requires trajectory hash, hash mismatch, status downgrade, PR pair sync |
| `test_manifest.py` | manifest defaults, schema strictness, weight sum, maintainers |
| `test_sandbox.py` | exact Docker argv isolation flags, backend selection, strict-mode gating (local backend rejected), admission stages |
| `test_dag.py` | source-heuristic DAG extraction, project/infrastructure layering, depth/fanout/SBOM metrics, pruning, merging, schema validation |
| `test_attribution.py` | git-blame authorship splitting, weighted scoring order, bloat guard, 20-lemma farming budget cap, trivial-wrapper folding, blank/comment line theft prevention, contributor block, PR preview |
| `test_translator.py` | provider parsing/retrying/redaction, dual routing, BM25 alignment + new-definition proposals, repair loop, preflight-before-compile, trajectory hashing, narrative structure and tactic-dump guard |
| `test_worker_github.py` | worker config roundtrip/env/redaction/permissions, GitHub client endpoints and Git Data API against a mock server, claim protocol (win/lose/release/renew/expiry/same-second races, loopback proxy bypass) |
| `test_worker_e2e.py` | full worker run against a real local git remote + mock GitHub API: claim → generate → local verification → single Git-Data commit → PR; GitHub Issue Form tasks; second worker loses; dry-run publishes nothing; failure releases the claim |
| `test_action.py` | the composite action scripts as real subprocesses: benign/malicious/protected diffs, kernel gating, attribution preview, report combining |
| `test_cli.py` | entry points for verifier, meta, translator and worker CLIs |
| `test_spec.py` | every bundled schema is inside the supported subset and the published examples validate |
| `test_lean_package.py` | Lean package layout/commands (`#rosettalean_dag`, `#rosettalean_tree`, `#rosettalean_type`); lake build when a toolchain exists |
| `test_security_p0.py` | every red-team P0 PoC: `admit`, French-quoted/`_root_.` identifiers, interpolated strings, `builtin_initialize`, Lean/Lake imports, attribute extensions, shadowed core names, notation/variable/include injection, `match` short-circuit pinning, mode-only/empty protected files, symlinks, copy-from parsing |
| `test_sandbox_audit.py` | sorry-warning enforcement on exit code 0, kernel axiom whitelist parsing, LocalSandbox audit wiring, Docker argv (Mathlib cache mount + axiom targets) |
| `test_kernel_type.py` | canonical elaborated-type comparison (metadata erasure, level/const changes) and admission wiring for base/head audits |
| `test_driver.py` | Windows path normalisation, content-addressed build cache, graceful degradation without `lake` |
| `test_rsi.py` | compression gain, cross-branch bridge, human-anchor BFS, trivial-identity policy, `rsi` CLI |
| `test_action_modes.py` | action `claim`/`claim-gc`/`attribution-sync`/`summarize` against a GitHub REST mock; RSI integration |
| `test_round2.py` | contract v1.1 hardening regressions: forged-claim leases, pagination, kernel-type requirement, protected build artifacts, RSI label scoping |
| `test_round3.py` | round-3 runtime close-out regressions: container entrypoint behaviour, image-baked RosettaLeanMeta, attribution-sync SBOM/AUTHORS regeneration, trajectory merge |
| `test_docs_consistency.py` | the published documents cannot drift from the implementation: repository paths, documented CLI commands and flags, published test count, action interface, documented Dockerfiles, toolchain pins, test coverage map |
| `test_round5.py` | fail-closed admission: an unterminated interpolated string is rejected instead of hiding its tail, the original red-team char-literal desync payload keeps both a new axiom pair and an injected verified pair visible, the independent text scanner disagrees loudly when the tokenizer goes blind, `warn.*` warning suppression and import-line swallowing are rejected, the kernel axiom audit covers def/abbrev/instance/axiom/opaque, and `[verifier]` manifest extras reach preflight, the CLI and the action |
| `test_protected_overlay.py` | built-in protected paths are always enforced on top of `collaboration.protected_files` (explicit replacement lists cannot weaken them), custom patterns still apply, overlapping patterns do not duplicate violations, maintainers remain exempt, malformed lists still fail schema validation, and the Action's static admission applies the same overlay |

## Fixtures

* `helpers.py` — synthetic downstream repositories, manifest templates, git commits
  as named authors, unified-diff builders, issue bodies;
* `mock_github.py` — in-process GitHub REST server implementing the claim referee
  bot, forks, branches, Contents + Git Data APIs and pull requests, with bearer-token checks and
  per-token identities (so two workers can race for the same issue).
