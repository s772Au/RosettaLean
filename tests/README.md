# tests

`pytest` suite for the whole monorepo. It runs **without network access, without
Docker and without a Lean toolchain** (the Lean build test skips itself when `lake`
is absent).

```bash
pytest -q                 # ~230 tests, ~25s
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
| `test_attribution.py` | git-blame authorship splitting, weighted scoring order, bloat guard, contributor block, PR preview |
| `test_translator.py` | provider parsing/retrying/redaction, dual routing, BM25 alignment + new-definition proposals, repair loop, preflight-before-compile, trajectory hashing, narrative structure and tactic-dump guard |
| `test_worker_github.py` | worker config roundtrip/env/redaction/permissions, GitHub client endpoints against a mock server, claim protocol (win/lose/release) |
| `test_worker_e2e.py` | full worker run against a real local git remote + mock GitHub API: claim → generate → local verification → publish PR; second worker loses; dry-run publishes nothing; failure releases the claim |
| `test_action.py` | the composite action scripts as real subprocesses: benign/malicious/protected diffs, kernel gating, attribution preview, report combining |
| `test_cli.py` | entry points for verifier, meta, translator and worker CLIs |
| `test_spec.py` | every bundled schema is inside the supported subset and the published examples validate |
| `test_lean_package.py` | Lean package layout/commands; lake build when a toolchain exists |

## Fixtures

* `helpers.py` — synthetic downstream repositories, manifest templates, git commits
  as named authors, unified-diff builders, issue bodies;
* `mock_github.py` — in-process GitHub REST server implementing the claim referee
  bot, forks, branches, contents API and pull requests, with bearer-token checks and
  per-token identities (so two workers can race for the same issue).
