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
docker build -f verifier/Dockerfile \
    --build-arg LEAN_TOOLCHAIN=leanprover/lean4:v4.36.0 \
    -t rosettalean/verifier:0.1.0 .
```

The image is built from `ubuntu:24.04` + the pinned Lean toolchain, with
RosettaLeanMeta prebuilt at `/opt/rosettalean_meta/.lake/build/lib/lean` so a host
without `lake` can still run kernel-type audits and DAG extraction. Mathlib is
restored from cache into the checkout by the Action and mounted read-only at
`/deps/packages` inside the container, so `--network=none` compilation never
rebuilds it.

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

## Contract v1.1 changes

* The Docker entrypoint custom ignore skips /src/.git and /src/.lake/packages and
  /src/.lake/build (the old ignore_patterns relative-path pattern never matched), and
  injects /src/.lake/build/lib/lean plus per-package build/lib/lean into LEAN_PATH so a
  prebuilt checkout works offline.
* Axiom audit uses strict full declaration names (no short-name fallback) and treats a
  non-zero probe exit as failure.
* The namespace parser pushes each dot segment of namespace Outer.Inner and pops only the
  matching end segment, so end Inner keeps namespace Outer active.
* Build artifacts (.lake paths, *.olean, *.ilean, object/binary outputs) are rejected in
  diff policy even for maintainers; protected_files cannot allow them.
* admission and rosettalean-verify pr compare elaborated kernel Expr types inside the
  network-disabled DockerSandbox and require the audit by default (kernel_type_audit
  records "passed" on success; --no-require-kernel-types is development-only).

## Round-3 runtime close-out

* Symlink policy: source-tree symlinks remain fatal; /src/.lake and /src/.lake/packages
  being symlinks remain fatal; only symlinks inside the official .lake/packages and
  .lake/build cache subtrees are skipped (batteries/docs/README.md is the real case).
* The entrypoint and DockerSandbox inject GIT_CONFIG_COUNT=1,
  GIT_CONFIG_KEY_0=safe.directory and GIT_CONFIG_VALUE_0=* so lake/git works on a
  host-owned read-only Mathlib mount.
* If .olean Permission denied is detected, both entrypoint and sandbox emit the
  concrete remediation chmod -R a+rX .lake.
* SORRY_WARNING_RE accepts declaration uses 'sorry', "sorry" and the Lean 4.36
  backtick form.
* SandboxConfig default memory_limit is 8g; /opt/rosettalean_meta ships prebuilt
  RosettaLeanMeta, and /deps/lean_meta is only mounted when the host supplies a
  prebuilt library.

## Round-4 final close-out

* DockerSandbox.run_extraction accepts allow_sorry; kernel_type_signature sets
  it and forwards ROSETTALEAN_ALLOW_SORRY_EXTRACT=1. The entrypoint treats sorry
  warnings as non-fatal only under that flag and only when a type_*.json output
  exists. Compile mode is unchanged and still fails closed on sorry.
* preflight.check_patches skips non-.lean FilePatch objects; protected-path and
  symlink policy remain independent of source scanning.
