# RosettaLean

**A knowledge-base-agnostic Natural Language ↔ Lean 4 translation engine, Proof-DAG
attribution analyzer, distributed edge-worker client and reusable GitHub Action
toolchain.**

RosettaLean is a *protocol and tooling layer*, not a corpus. It does not host
mathematics; it makes zero-server (GitHub-native) mathematics repositories such as
[OpenPolymath](https://github.com/s772Au/OpenPolyMath) possible by defining how paired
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
| `worker/` | `rosettalean` / `rosettalean-cli`: the volunteer edge client (claim → generate → verify → PR) |
| `action/` | reusable composite GitHub Action + container variant |
| `tests/` | pytest suite: malicious payload matrix, DAG/scoring, translator mocks, worker end-to-end against a mock GitHub |

## Quick start

```bash
python -m pip install -e ".[dev]"
pytest                                  # 483 tests (Lean and symlink checks require platform support)
```

Use Linux or WSL2 with Docker for kernel checks. Windows supports the Python
tools and static checks. Install Lean in the environment that runs Lake.

For a downstream PR, commit each changed Lean file with its matching Markdown
narrative. Include at least one contributor even for an open proof. Generate
`change.diff` with `git diff origin/main...HEAD > change.diff`. The manifest
command validates configuration only. The PR command checks the repository
pins. Omit `--skip-compile` for kernel verification. The composite Action adds
the contribution preview and can enforce attribution freshness.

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

## Frozen contract v1.1 (additive to v1.0)

RosettaLean and downstream repositories (OpenPolyMath) share one frozen interface,
normatively specified in [spec/README.md](spec/README.md):

| Interface | v1.0 value |
| --- | --- |
| Lean toolchain | `leanprover/lean4:v4.36.0` everywhere (manifest, `lean-toolchain`, verifier image) |
| Manifest | `[project]`, `[paths]` (+ optional `registration_files`), `[lean]`, `[claims]` (`ttl_hours` 2, `max_active_claims_per_user` 3), `[rsi]` (compression 0.15, cross-branch bridge, anchor distance 2, trivial identity policy) |
| Frontmatter | `schema_version: 1`, required `joint_attribution` rendered after the personal authors |
| Action | `mode` ∈ `verify` / `claim` / `claim-gc` / `attribution-sync`; outputs `verdict`, `checked`, `sorry-count`, `changed-paths`; `sandbox` ∈ `docker` / `auto` / `local`, `allow-local` default `false` |
| Worker CLI | `init` / `run` / `verify-local` / `translate` / `status` |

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
`implemented_by`, `@[extern]`, `native_decide`, `unsafeCast`, `admit`, `#eval`,
`#run_cmd`, `IO.`, `System.`, custom `elab`/`macro`/`syntax` declarations,
`initialize`/`builtin_initialize`, imports of
`Lean`/`Lean.Elab`/`Lean.Meta`/`Init.System`/`Lake`, the attribute forms
`@[command_elab]`/`@[term_elab]`/`@[tactic]`/`@[init]`/`@[macro]`/`@[elab]`/
`@[implemented_by]`/`@[extern]`/`[csimp]`, notation/`infix*`/`prefix`/`postfix`,
`include`/`variable` injection and declarations that shadow core type names.

The lexer neutralises Lean's obfuscation layers before matching: French-quoted
identifiers (`«sorryAx»`), `_root_.` prefixes and interpolated strings
(`s!"{sorryAx ...}"`) are normalised/tokenized so their code is actually scanned.

The same pipeline enforces the protected-file policy (no ordinary contributor PR
may touch `.github/**`, `lakefile.*`, `lean-toolchain`, `rosettalean.toml`, while
`paths.registration_files` entry points are explicitly modifiable), rejects path
traversal, binary `.lean` blobs, every symbolic link (diff mode `120000` and git
index entries alike), mode-only/empty-file diffs on protected paths, and pins
theorem statements to the merge base.

Kernel execution is not trusted on exit code alone: any "declaration uses 'sorry'"
warning fails the run, and every changed theorem/lemma passes a `#print axioms`
audit restricted to `{propext, Classical.choice, Quot.sound}`. Finally the
elaborated `ConstantInfo.type` of each pinned declaration is compared between base
and head, so shadowing tricks that elaborate to a different statement are caught
even when the tokens look identical.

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
declaration's exact range, filtered to real code lines so blank/comment padding
cannot steal credit) and the whole target theorem has a fixed attribution budget:
splitting work into many wrappers cannot mint extra total credit, and trivial
wrappers are folded out entirely. Output: a contributor block sorted by descending
score with deterministic tie-breaking and the project joint attribution appended.
The `[rsi]` gates then reject mediocre changes: minimum compression gain when
refactoring verified modules, a required cross-branch dependency bridge, and a BFS
distance limit to another literature-anchored module.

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
narrative → run the full admission pipeline locally → publish through the Git Data
API as a single commit (Contents API fallback) → open a PR with `Closes #N`, the
trajectory summary and the attribution preview. Failure always releases the claim,
and an expired lease never deadlocks the issue.

## Reusable GitHub Action

```yaml
- uses: s772Au/RosettaLean/action@<reviewed-40-character-commit-sha>
  with:
    mode: verify                    # verify | claim | claim-gc | attribution-sync
    config: rosettalean.toml
    sandbox: docker                 # docker | auto | local
    allow-local: "false"
```

Modes: `verify` runs static admission → pinned toolchain + Mathlib cache →
network-denied kernel check with sorry/axiom/type audits → paired-document
conformance → Proof DAG extraction, RSI gates and attribution preview comment.
`claim` implements the `/claim`/`/release` referee with the per-user concurrency cap;
`claim-gc` expires stale leases; `attribution-sync` regenerates frontmatter,
`AUTHORS.md` and the SBOM after a merge. The image tag is content-addressed by the
`lean-toolchain` hash and the image is built with
`--build-arg LEAN_TOOLCHAIN=$(cat lean-toolchain)`, so a toolchain bump invalidates
both the image and the Lake cache. See `action/README.md`.

## Security model in one paragraph

Every external patch is hostile until proven otherwise: it is tokenised, screened
against the forbidden-construct matrix, checked against the protected-path policy,
pinned to the merge-base statement, and only then compiled inside a network-denied
container with rlimits. The compiler output itself is audited for sorry warnings and
kernel axioms, statement pinning is reinforced with an elaborated-type comparison,
and symbolic links are rejected outright. The reviewer sees the exact token/line
that violated a rule, the DAG-based attribution preview plus RSI gate results, and
the trajectory hash that links the proof to its generation evidence.
`spec/security.md` is the normative version, including the documented residual risks.

## Development

```bash
pytest -q                 # 483 tests (Lean and symlink checks require platform support); no network, no Docker
cd lean_meta && lake build  # Lean 4.36.0 extractor build (verified under WSL2)
docker build -f verifier/Dockerfile -t rosettalean/verifier:0.1.0 .
```

The test-suite covers, among other things: the full malicious-payload matrix (sorry,
axiom, native_decide, `#eval`, `IO.Process.spawn`, tampered theorem signatures),
statement pinning and protected-path enforcement, DAG extraction/layering/scoring on
a real two-author git history, the translator repair loop and tactic-dump guard,
and a complete worker claim→generate→verify→PR run against a local mock GitHub API
and a real git remote.

## License

Apache License 2.0. See `LICENSE` and `NOTICE`.

## Round-3 runtime close-out

The verifier image now builds from the repository root with a single Dockerfile
(docker build -f verifier/Dockerfile -t rosettalean/verifier:0.1.0 .). It bakes
RosettaLeanMeta under /opt/rosettalean_meta, so a pure-Docker host without lake can
run kernel-type audits and DAG extraction unchanged.

Runtime fixes: official Mathlib .lake/packages symlinks are allowed while source-tree
symlinks and .lake or .lake/packages symlinks stay fatal; container git gets
safe.directory via GIT_CONFIG_*; the Action chmods the restored .lake cache to a+rX
because lake exe cache get writes 0600 oleans; the Lean 4.36 backtick sorry warning is
matched by the exact same pattern in entrypoint and sandbox; and the default sandbox
memory limit is 8g for full import Mathlib.

## Round-4 final close-out

* Kernel type extraction sets ROSETTALEAN_ALLOW_SORRY_EXTRACT=1 only for the
  type probe, so an open_sorry base signature (for example cauchy_schwarz.lean)
  can be elaborated while head-side sorry remains blocked by preflight, compile
  and axiom audit. The probe must still exit 0 and write /out/type_*.json.
* preflight.check_patches scans only patches touching .lean files; a PR that
  closes a theorem and updates its paired .md narrative (which may quote
  sorry/axiom as history) is no longer falsely rejected. Path policy still
  covers every changed file independently.
