# translator

Bidirectional NL ↔ Lean 4 translation with a mandatory retrieval alignment step and
complete trajectory evidence. No agent framework, no SDK: one OpenAI-compatible
HTTP client and deterministic local checks.

```bash
rosettalean-translate --base-url http://localhost:11434/v1 --model qwen2.5-coder:14b \
    formalize --theorem-id openpolymath.number_theory.exists_prime_gt \
    --lean-name OpenPolymath.NumberTheory.exists_prime_gt \
    --statement "For every natural number n there is a prime p with n < p." \
    --lean-file theorems/number_theory/primes.lean \
    --context theorems/number_theory/primes.lean --repo-root . --index mathlib-index.jsonl
```

## Provider layer

`providers.py`

* `RouteConfig` — base URL (must include `/v1`), model, optional key, sampling;
* `OpenAICompatibleProvider` — retrying chat-completions client over an injectable
  transport; parses both `content` and `reasoning_content`; never retries mutations,
  retries 408/429/5xx with exponential backoff; keys are only sent in the
  `Authorization` header and redacted in diagnostics;
* `RouterConfig` / `ProviderRouter` — **dual routes**: `reasoning` (plan, repair
  diagnosis) and `execution` (Lean emission). They can be different deployments
  (local executor + remote reasoner);
* `MockProvider` — scripted provider used by the tests and offline demos.

Environment fallbacks: `ROSETTALEAN_BASE_URL`, `ROSETTALEAN_API_KEY`,
`ROSETTALEAN_REASONING_MODEL`, `ROSETTALEAN_EXECUTION_MODEL`.

Local endpoints (`localhost`, `127.0.0.1`, `::1`) are contacted through an opener
with an empty proxy map, so a system `HTTP(S)_PROXY` cannot turn a local Ollama
call into an HTTP 502.

## Retrieval alignment (RAG hook)

`rag.py` — BM25 over a JSONL corpus of declarations
(`{"name","kind","signature","module","doc"}`). Build it from any Lean checkout:

```bash
rosettalean-translate build-index --root /path/to/mathlib --out mathlib-index.jsonl
```

`MathlibIndex.align(nl_statement, proposed_names, repo_index=...)` returns the reuse
candidates (scored, layer-tagged), the unmatched terminology and explicit new
definition proposals. The rendered block is embedded in **every** plan and
generation prompt: the model is told what already exists before it may write code.
The formalizer appends the target's Lean signature to the retrieval query so
concepts whose names only occur in the formal statement are found too.

## NL → Lean with repair

`formalize.py`

1. retrieval + alignment (trajectory `retrieval`/`alignment` events);
2. reasoning model plans; execution model emits a fenced Lean file;
3. the candidate is parsed: target declaration must keep its **pinned signature**;
4. static preflight runs; **a candidate that fails preflight is never compiled**;
5. kernel check via the verifier's compiler backend (`RepoCompiler` writes the
   candidate into the checkout, compiles, restores);
6. on failure the reasoner diagnoses and the executor repairs, up to
   `max_repair_rounds`; every attempt is recorded.

`FormalizationResult.verified` is true only when the kernel check actually ran and
passed. Without a compiler the result is `ok` but `verified == False` and carries a
warning — callers must not publish it as verified.

## Lean → NL (structured narrative)

`informalize.py` refuses to translate tactic-by-tactic. It renders:

* informal statement (+ LaTeX),
* proof idea (DAG metrics, optionally enriched by the reasoning model),
* key project lemmas with depth/fanout/AST sizes and folded dependency lists,
* proof-state tree from `lean_meta` (nested subgoals),
* infrastructure SBOM (folded),
* attribution and references.

A guard post-processes the result and rejects documents that are mostly tactic
lines (`NarrativeError`), including LLM enrichment output; enrichment failures
degrade to the deterministic narrative with a warning.

## Trajectories and pairs

`trajectory.py` — append-only JSONL (header + typed events) with a sha256 digest
over the raw bytes; `summarize_trajectory` feeds the PR body.
`pipeline.py` — joins formalization, narrative and the verifier's canonical
frontmatter builder into one `PairDocument`; it refuses to mark a pair `verified``
without a kernel-checked formalization.

## Layout

| File | Responsibility |
| --- | --- |
| `providers.py` | OpenAI-compatible client, dual-route router, scripted provider |
| `rag.py` | declaration corpus, BM25 retrieval, alignment / new-definition proposals |
| `formalize.py` | plan → generate → check → repair loop |
| `informalize.py` | Proof DAG + proof tree → structured Markdown, tactic-dump guard |
| `trajectory.py` | JSONL trajectories, digests, summaries |
| `pipeline.py` | end-to-end orchestration and pair assembly |
| `cli.py` | `rosettalean-translate` |
