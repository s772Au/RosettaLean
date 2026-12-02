# verifier

Admission verifier for RosettaLean repositories. See [../spec/security.md](../spec/security.md)
for the normative policy.

```bash
pip install -e .
rosettalean-verify manifest --config rosettalean.toml
rosettalean-verify preflight theorems/number_theory/foo.lean
rosettalean-verify preflight --diff change.diff --root .
rosettalean-verify pr --diff change.diff --base origin/main --skip-compile
rosettalean-verify verify theorems/number_theory/foo.lean --backend local
```

## Backends

| Backend | Isolation | Use |
| --- | --- | --- |
| `DockerSandbox` | `--network=none`, read-only mounts, rlimits | required for CI admission |
| `LocalSandbox` | none (host `lake env lean`) | developer loop, never accepted in strict mode |

Build the image once (the build arg pins the kernel used for compilation):

```bash
docker build --build-arg LEAN_TOOLCHAIN=leanprover/lean4:v4.36.0 \
    -t rosettalean/verifier:0.1.0 verifier/
```

The image is built from `ubuntu:24.04` + elan; Mathlib is restored from cache into
the checkout by the Action and mounted read-only at `/deps/packages` inside the
container, so `--network=none` compilation never rebuilds it.

## Acceptance is not `returncode == 0`

A clean exit code is only the first gate. The verifier additionally rejects:

* any transcript containing `warning: declaration uses 'sorry'`;
* any declaration whose `#print axioms` audit reports axioms outside
  `{propext, Classical.choice, Quot.sound}` (`sorryAx`, `Lean.ofReduceBool`,
  `Lean.trustCompiler`, user axioms, or a missing audit result);
* any declaration whose elaborated type (`#rosettalean_type`) differs between the
  base and head revisions.

The static layer neutralises identifier obfuscation (`«sorryAx»`, `_root_.`),
tokenizes interpolation expressions inside `s!"..."` strings, and blocks attribute
extensions, metaprogramming imports, declaration-injection syntax and core-name
shadowing (see [../spec/security.md](../spec/security.md) §4b/§4c).

Diff handling rejects symlinks (mode `120000`, including index-only entries),
binary `.lean` blobs and path traversal; mode-only/empty-file diffs keep their
`diff --git` fallback paths so protected files cannot be touched invisibly.

## Modules

| File | Responsibility |
| --- | --- |
| `tokenize.py` | Lean 4 lexer: comments/strings separated, interpolation expressions tokenized, identifiers normalised |
| `rules.py` | data-driven admission rules + attribute/import/shadow hazards |
| `preflight.py` | static scan over files and diffs (per-file rules for `open_sorry`) |
| `diff.py` | unified-diff parsing, fallback paths, symlink/mode-only rejection, protected-path policy |
| `signature.py` | declaration parsing, statement pinning, kernel type comparison |
| `pairs.py` | paired `.lean`/`.md` conformance |
| `frontmatter.py` | YAML frontmatter read/write |
| `schema.py` | closed-subset JSON Schema validator |
| `manifest.py` | `rosettalean.toml` load/default/validate |
| `sandbox.py` | Docker/local compilation backends |
| `admission.py` | stage orchestration |
| `gitutil.py` | git CLI helpers (base blobs, blame) |
