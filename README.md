# RosettaLean

**A knowledge-base-agnostic Natural Language ↔ Lean 4 translation engine, Proof-DAG
attribution analyzer, distributed edge-worker client and reusable GitHub Action
toolchain.**

RosettaLean is a *protocol and tooling layer*, not a corpus. It does not host
mathematics; it makes zero-server (GitHub-native) mathematics repositories such as
[OpenPolymath](https://github.com/OpenPolymath) possible by defining how paired
informal/formal artifacts, Proof DAGs, claim locks, sandboxed admission and
contribution scoring interact.

```
                 ┌────────────────────────────────────────────────────────────┐
                 │              downstream math repository (GitHub)           │
                 │  rosettalean.toml · theorems/<domain>/<name>.{lean,md}     │
                 │  trajectories/ · dag/ · issues with /claim protocol        │
                 └───────▲───────────────────────────────▲────────────────────┘
                         │                               │
        PR + DAG + pair  │                     Issue + /claim│
                         │                               │
  ┌──────────────────────┴──────────┐   ┌──────────────────┴───────────────────┐
  │  action/  (GitHub Action)       │   │  worker/  (rosettalean-cli)          │
  │  static preflight → sandbox     │   │  claim → translate → verify locally  │
  │  → pairs → DAG → PR comment     │   │  → fork/branch/PR                    │
  └───────────────▲─────────────────┘   └──────────────▲───────────────────────┘
                  │                                    │
   ┌──────────────┴──────────┐          ┌──────────────┴────────────────┐
   │ verifier/               │          │ translator/                   │
   │ token-level Lean lexer  │          │ OpenAI-compatible provider    │
   │ admission rules         │          │ RAG alignment + repair loop   │
   │ diff path policy        │          │ Proof DAG → structured Markdown│
   │ statement pinning      │          └──────────────▲────────────────┘
   │ docker sandbox         │                         │
   └──────────────▲─────────┘          ┌──────────────┴────────────────┐
                  │                    │ lean_meta/                    │
                  └────────────────────┤ Lean 4 metaprogramming DAG    │
                                       │ extractor + attribution engine│
                                       └───────────────────────────────┘
```

## Repository layout

| Path | Contents |
| --- | --- |
| `spec/` | normative protocol: JSON Schemas, paired-file rules, `/claim` protocol, security policy, examples |
| `lean_meta/` | Lean 4 Lake package (`#rosettalean_dag`, `#rosettalean_tree`) + Python DAG/attribution engine |
| `verifier/` | `rosettalean-verify`: token-level preflight, diff path policy, statement pinning, pair conformance, network-denied Docker sandbox |
| `translator/` | `rosettalean-translate`: NL → Lean with mandatory Mathlib retrieval + iterative repair, Lean → structured Markdown |
| `worker/` | `rosettalean-cli`: the volunteer edge client (claim → generate → verify → PR) |
| `action/` | reusable composite GitHub Action + container variant |
| `tests/` | pytest suite: malicious payload matrix, DAG/scoring, translator mocks, worker end-to-end against a mock GitHub |

## Quick start

```bash
python -m pip install -e ".[dev]"
pytest                                  # 232 tests, no network, no Lean needed
```

Local checks on a downstream repository:

```bash
rosettalean-verify manifest --config rosettalean.toml
rosettalean-verify preflight --diff change.diff --root .
rosettalean-verify pr --diff change.diff --base origin/main --skip-compile
rosettalean-verify pairs --root .
```

Run the volunteer worker against a repository:

```bash
rosettalean-cli init --token "$GH_TOKEN" --login alice --owner OpenPolymath --repo openpolymath \
    --base-url http://localhost:11434/v1 --model qwen2.5-coder:14b
rosettalean-cli status --limit 5
rosettalean-cli run --issue 42 --verifier-backend local   # claim → verify → PR
```

## The five pieces

### 1. Protocol (`spec/`)

Everything is a file format or a JSON Schema, so implementations never need to
depend on RosettaLean itself:

* `rosettalean.toml` (schema: `spec/schemas/rosettalean.schema.json`) pins the Lean
  toolchain, Mathlib revision, paired-file root, claim-lease timeout (default 2h)
  and attribution weights;
* each theorem is a pair `theorems/<domain>/<name>.lean` + `.../name.md` whose YAML
  frontmatter records id, status (`open_sorry`/`verified`), source reference,
  layered dependencies, generated contributors and `trajectory_hash`;
* `dag/<domain>/<name>.json` is a Proof DAG (schema: `dag.schema.json`);
* `trajectories/<domain>/<name>.jsonl` is an append-only JSONL record of every
  retrieval/prompt/compile/repair step (schema: `trajectory.schema.json`);
* issues carry a `rosettalean:meta` block and are locked with the `/claim` protocol
  (bot lease preferred, deterministic first-come fallback).

### 2. Static admission (`verifier/`)

Untrusted `.lean` patches are text that executes code during elaboration, so
nothing is compiled before the static stages pass. The lexer separates comments,
strings and code, and the rules match **tokens**, not substrings — `sorry` in a
docstring is fine, an identifier `sorry_free` is fine, a tactic `sorry` is not.

Rejected: `sorry`, `sorryAx`, `axiom`, `opaque`, `unsafe`, `partial`,
`implemented_by`, `@[extern]`, `native_decide`, `unsafeCast`, `#eval`, `#run_cmd`,
`IO.`, `System.`, custom `elab`/`macro`/`syntax` declarations, `initialize`.
The same pipeline enforces the protected-file policy (no ordinary contributor PR
may touch `.github/**`, `lakefile.*`, `lean-toolchain`, `rosettalean.toml`), rejects
path traversal and binary `.lean` blobs, and pins theorem statements to the merge
base (only proof bodies may change).

Kernel checks run in `verifier/Dockerfile`: `--network=none`, read-only source
mount, tmpfs workdir, `--memory/--cpus/--pids-limit`, `--cap-drop=ALL`,
`no-new-privileges`, non-root user, no secrets in the environment.

### 3. Proof DAG + attribution (`lean_meta/`)

The Lean package loads the compiled `Lean.Environment` and walks `ConstantInfo`
values/types to emit the DAG. The Python layer finalises graph metrics, splits the
graph into an **infrastructure SBOM** (Mathlib/external material, never attributed)
and a **project layer** (in-repo declarations), then scores contributors:

```
value(lemma) = w_ref·direct_reference + w_comp·log(statement/proof)
            + w_depth·(project work encapsulated below it)
            + w_reuse·log1p(fanout among project lemmas)
```

Proof bloat earns zero compression credit, so dumping thousands of trivial lemmas
cannot buy authorship. Attribution is line-share aware (git blame over the
declaration's exact range). Output: a contributor block sorted by descending score
with deterministic tie-breaking and the project joint attribution appended.

### 4. Bidirectional translation (`translator/`)

* Provider layer: any OpenAI-compatible endpoint (OpenAI, DeepSeek, vLLM, Ollama,
  llama.cpp) with **dual routes** — a reasoning model for planning/repair
  diagnosis and an execution model for Lean emission. No SDK, no vendor lock-in,
  no telemetry.
* NL → Lean is *retrieval-first*: every prompt embeds the alignment block, so the
  model is told about existing Mathlib/repository declarations before it may write
  anything; unmatched concepts become explicit *new definition proposals*.
* The candidate is checked statically and then compiled, with a reasoning→execution
  repair loop; every step lands in the trajectory JSONL.
* Lean → NL is forbidden from being a tactic transcript: the narrative is rendered
  from the Proof DAG (dependency layers, key lemmas, compression) and the proof
  tree (subgoal structure) into a structured Markdown document with folded
  sections and LaTeX.

### 5. Zero-server edge worker (`worker/`)

`rosettalean-cli` keeps all secrets local (GitHub PAT and model keys never leave the
machine; the config file is written 0600 and redacted everywhere). Flow: claim the
issue with `/claim` and wait for confirmation → clone anonymously → generate proof
→ commit locally → extract DAG → blame + score attribution → render the paired
narrative → run the full admission pipeline locally → publish through the GitHub
Contents API → open a PR with `Closes #N`, the trajectory summary and the
attribution preview. Failure always releases the claim.

## Reusable GitHub Action

```yaml
- uses: rosettalean/rosettalean/action@v1
  with:
    config: rosettalean.toml
    sandbox: docker
```

Stages: static admission → pinned toolchain + Mathlib cache → network-denied kernel
check → paired-document conformance → Proof DAG extraction and attribution preview
comment (`actions/cache`, `lake exe cache get`, artifacts, PR annotations).
See `action/README.md`.

## Security model in one paragraph

Every external patch is hostile until proven otherwise: it is tokenised, screened
against the forbidden-construct matrix, checked against the protected-path policy,
pinned to the merge-base statement, and only then compiled inside a network-denied
container with rlimits. The reviewer sees the exact token/line that violated a rule,
the DAG-based attribution preview, and the trajectory hash that links the proof to
its generation evidence. `spec/security.md` is the normative version, including the
documented residual risks.

## Development

```bash
pytest -q                 # 232 tests; no network, no Docker, no Lean required
cd lean_meta && lake build  # verifies the Lean extractor (requires elan)
docker build -t rosettalean/verifier:0.1.0 verifier/
```

The test-suite covers, among other things: the full malicious-payload matrix (sorry,
axiom, native_decide, `#eval`, `IO.Process.spawn`, tampered theorem signatures),
statement pinning and protected-path enforcement, DAG extraction/layering/scoring on
a real two-author git history, the translator repair loop and tactic-dump guard,
and a complete worker claim→generate→verify→PR run against a local mock GitHub API
and a real git remote.

## License

Apache License 2.0. See `LICENSE` and `NOTICE`.
