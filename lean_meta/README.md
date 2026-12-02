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

### Build

```bash
cd lean_meta
lake build                       # requires elan + the pinned toolchain
```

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

The driver copies this package into `<repo>/.rosettalean/lean_meta`, adds a local
`require` to the lakefile (restored afterwards), writes a wrapper module, runs
`lake env lean`, and finalises the JSON. No network access is required for a path
dependency.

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

## CLI

```bash
rosettalean-meta extract --root . --file theorems/x/y.lean --name My.y \
    --backend auto --out-dag dag/y.json --out-tree dag/y-tree.json
rosettalean-meta score --dag dag/y.json --root . --config rosettalean.toml
rosettalean-meta preview --head score.json --head-dag dag/y.json
rosettalean-meta sbom --dag dag/y.json
rosettalean-meta validate --dag dag/y.json
```
