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

Build the image once:

```bash
docker build -t rosettalean/verifier:0.1.0 verifier/
```

## Modules

| File | Responsibility |
| --- | --- |
| `tokenize.py` | Lean 4 lexer (comments/strings separated) |
| `rules.py` | data-driven admission rules |
| `preflight.py` | static scan over files and diffs |
| `diff.py` | unified-diff parsing + protected-path policy |
| `signature.py` | declaration parsing and statement pinning |
| `pairs.py` | paired `.lean`/`.md` conformance |
| `frontmatter.py` | YAML frontmatter read/write |
| `schema.py` | closed-subset JSON Schema validator |
| `manifest.py` | `rosettalean.toml` load/default/validate |
| `sandbox.py` | Docker/local compilation backends |
| `admission.py` | stage orchestration |
| `gitutil.py` | git CLI helpers (base blobs, blame) |
