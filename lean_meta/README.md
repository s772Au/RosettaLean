# lean_meta

Lean 4 metaprogramming extractor plus the Python analysis layer:

* **Lean package** (`lakefile.toml`, `RosettaLeanMeta/`) - two commands that run
  inside the target project's elaboration;
* **Python package** (`rosettalean_meta/`) - drives the extractor, ships the
  offline source-heuristic fallback, scores attribution from the DAG and renders
  contributor blocks / PR previews.

## The Lean commands

```lean
import RosettaLeanMeta
import MyProject.Theorems.Foo
open RosettaLeanMeta

#rosettalean_dag "MyProject.Foo.theorem_name" "dag.json" "local_names.txt"
#rosettalean_tree "MyProject.Foo.theorem_name" "tree.json"
#rosettalean_type "MyProject.Foo.theorem_name" "type.json"
```

`local_names.txt` contains one dotted declaration name per line. Declarations
listed there are **project layer** (attributable); everything else is
**infrastructure** and goes into the SBOM only. The split is what prevents the
"Mathlib weight explosion": a proof can reference thousands of library lemmas and
nobody's score changes.

`#rosettalean_dag` walks the compiled `Lean.Environment` from the target constant:

* for every reachable `ConstantInfo` it records the declaration kind, the AST size
  of the type (`statement_size`) and of the elaborated value (`proof_size`),
  and the direct dependency set split by where the constant occurs
  (`type` / `value` / `both`);
* graph metrics (depth, fanout, SBOM, edge list) are finalised by the Python
  driver (`rosettalean_meta.driver`), which also injects the module names and
  statement text from the source;
* the artifact validates against `spec/schemas/dag.schema.json`.

`#rosettalean_tree` emits the **elaborated proof-term structure**: every node
labels the head constant of an application spine and lists its arguments as
children. Per-tactic *goal stacks* are only available while the source file is
being elaborated; this command is honest about that and labels its artifact
`"kind": "proof-term-structure"`.

`#rosettalean_type` emits the canonical kernel-level type of a declaration
(`ConstantInfo.type`): binder names, source positions and metadata are erased,
while const names, universe structure, binder info and application shape are
preserved. The admission pipeline compares the base and head trees to catch
statement changes that token-level pinning cannot see.

### Build

```bash
cd lean_meta
lake build                       # requires elan + leanprover/lean4:v4.36.0
```

The pinned toolchain is `leanprover/lean4:v4.36.0`; the same string is declared in
`[lean].toolchain` and in the verifier image build.

### Driving it from Python

```python
from rosettalean_meta.driver import extract_artifacts

result = extract_artifacts(
    root="path/to/repo",
    lean_file="theorems/number_theory/primes.lean",
    lean_name="OpenPolymath.NumberTheory.infinites_primes",
    backend="auto",              # lean-meta, falling back to source-heuristic
)
print(result.backend, result.dag["metrics"], result.dag_hash)
```

The driver never edits the target repository's `lakefile.toml` or
`lake-manifest.json`. It builds `RosettaLeanMeta` once into a content-addressed
cache (`~/.cache/rosettalean/lean_meta/<source+toolchain hash>/`), then runs a
wrapper module with `lake env lean` while injecting the built library through
`LEAN_PATH`. Lake appends inherited `LEAN_PATH` entries, so the target project's
Mathlib search path is preserved. All paths handed to Lean are normalised to
forward slashes (a Windows path inside a Lean string literal would otherwise be
parsed as an escape sequence).

## Offline fallback

Without a toolchain, `backend="source"` derives the DAG from tokenised sources:
declarations, namespace scopes, signatures and bodies are parsed exactly, local
references resolve by qualified/short name, and external references are recognised
when they look like qualified globals. Elaboration-dependent details (implicits,
instance synthesis, macro expansion) are invisible and the artifact says so with
`"backend": "source-heuristic"`.

## Attribution scoring

`rosettalean-meta score --dag dag.json --root . --rev HEAD` blames each project
declaration over its exact line range (so co-authored lemmas split by line share),
then computes:

| Signal | Meaning |
| --- | --- |
| direct_reference | the lemma is invoked directly by the root theorem |
| compression | `log(statement/proof)`, clipped at 0; bloated proofs earn nothing |
| depth | share of project-layer work encapsulated below the lemma |
| reuse | fanout among project declarations |

Only project-layer nodes can earn credit. The resulting block is sorted by
descending score, ties by name, and terminated by the joint attribution line from
`rosettalean.toml`.

Attribution is budgeted per target theorem: the total credit is normalised to a
fixed budget (100), so splitting a proof into twenty short lemmas cannot mint
extra score. Trivial wrappers (proof AST <= 5, no project dependency, statement
<= 8) are folded out of the attribution entirely.

## RSI gates (anti-mediocrity)

`rosettalean_meta.rsi` implements the `[rsi]` contract:

* **compression gain** — mean per-node statement/(statement+proof) share over the
  project layer; enforced when refactoring a previously `verified` module
  (`min_compression_gain`, default 0.15);
* **cross-branch bridge** — the target's project closure must involve at least
  two distinct mathematical domain directories (`require_cross_branch_bridge`);
* **human anchor distance** — BFS over dependency edges to a node from another
  literature-anchored module (`max_human_anchor_distance`, default 2);
* **trivial identity policy** — `fold` reports tiny wrappers without failing,
  `reject` turns them into a gate violation.

The Action runs `evaluate_rsi` in verify mode and fails on any gate violation.
For source-only previews, a short tactic in an unchanged, previously verified
import is reported separately. Its token count cannot establish the size of its
Lean proof. The check still applies to proposed roots and changed modules.
The Lean backend always checks the complete DAG.

## CLI

```bash
rosettalean-meta extract --root . --file theorems/x/y.lean --name My.y \
    --backend auto --out-dag dag/y.json --out-tree dag/y-tree.json
rosettalean-meta score --dag dag/y.json --root . --config rosettalean.toml
rosettalean-meta preview --head score.json --head-dag dag/y.json
rosettalean-meta sbom --dag dag/y.json
rosettalean-meta validate --dag dag/y.json
rosettalean-meta rsi --dag dag/y.json --base-dag dag/y-base.json \
    --base-status verified --anchor-file anchors.json --config rosettalean.toml
```

## Contract v1.1 changes

* Proof tree extraction strips outer lam/letE/mdata binders before walking the application
  spine. Without it, universally quantified or let-style proofs produced empty children;
  with it, real proofs such as amgm_two yield non-empty structural subtrees.
* The RSI module exposes the frozen metric name ast_statement_ratio (statement share per
  node) alongside compression_metric, and evaluate_rsi accepts applies_to_labels/labels so
  out-of-scope PRs get informational gate results instead of violations.
* Scoring uses one 0-100 scale with two decimals and a fixed total_budget: the root theorem
  author keeps a guaranteed backbone floor (root_backbone_floor), root proofs are exempt
  from the bloat penalty, and same-author helper lemmas aggregate with diminishing
  marginal returns (helper_marginal_decay). Five medium helpers can no longer take almost
  all of the root author credit.
