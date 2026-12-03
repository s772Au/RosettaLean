# Zero-trust admission policy for Lean patches

Externally submitted `.lean` patches are **hostile input**. They are text that, if handed
to `lake env lean`, executes arbitrary code during elaboration. Therefore RosettaLean never
compiles an untrusted patch before a static preflight has proven the patch contains no
admissible escape hatch, and never compiles it outside a network-denied, resource-bounded
sandbox.

## 1. Admission pipeline

```
 PR diff
   |
   v
 [1] path policy        -- ordinary contributors may not touch protected files
   |
   v
 [2] static preflight   -- token-level scan of changed .lean lines and added files
   |
   v
 [3] signature pinning  -- theorem statements at merge-base vs PR head
   |
   v
 [4] sandbox kernel check -- docker: --network=none, read-only mounts, rlimits
   |
   v
 [5] pair conformance   -- .md updated, frontmatter valid, trajectory hash agrees
   |
   v
 [6] attribution refresh -- generated contributor block must match the engine output
```

Any failing stage is a hard failure; stages 1-3 run before anything is compiled.

## 2. Static preflight rules

Matching is performed on a **Lean token stream**, not on raw substrings. Line comments
(`--`), nested block comments (`/- -/`) and string/char literals are removed before
matching, and identifiers are matched on token boundaries. Consequence: the word `sorry`
in a docstring is fine, an identifier `sorry_free` is fine, but a tactic `sorry` is not.

### 2.1 Mathematical-reliability violations

| Token / construct | Why rejected |
| --- | --- |
| `sorry` | admits the goal; the module is not proved |
| `sorryAx` | explicit application of the unsound axiom |
| `axiom` | introduces a new global assumption |
| `opaque` | hides a definition body from the kernel's reduction |
| `native_decide` | trusts an unverified native oracle for `Decidable` instances |
| `unsafe` | leaves the safe fragment |
| `partial` | admits non-terminating definitions |
| `implemented_by` | replaces the kernel-visible body with opaque code |
| `@[extern ...]` | binds a declaration to a host-language implementation |
| `unsafeCast` | bypasses type checking at the term level |

All nine are hard errors. `unsafeCast` is rejected because it reintroduces the
same escape hatch that `unsafe` blocks at declaration level.

### 2.2 Compile-time code execution

| Token / construct | Why rejected |
| --- | --- |
| `#eval`, `#eval!` | executes a term while elaborating |
| `#run_cmd` | runs a shell command while elaborating |
| any name starting with `IO.` | arbitrary side effects from a proof file |
| any name starting with `System.` | process, filesystem and environment access |
| `elab`, `elab_rules` | custom elaborator = arbitrary compile-time code |
| `macro`, `macro_rules` | custom macro = arbitrary syntax transformation |
| `syntax`, `declare_syntax_cat` | custom parser surface that feeds macros/elaborators |
| `initialize` | runs side-effecting code when the module is loaded (hardening beyond the minimum list: initializers belong to tooling, not the corpus) |

### 2.3 Path policy

Ordinary contributor PRs (author not in `collaboration.maintainer_handles` and PR author
association not `OWNER`/`MEMBER` when the API is authoritative) may not modify:

`.github/**`, `lakefile.toml`, `lakefile.lean`, `lake-manifest.json`, `lean-toolchain`,
`rosettalean.toml`, plus every glob in `collaboration.protected_files`.

Renames *and* copies are checked against the same policy using both sides of the rename.

## 3. Statement pinning

The verifier extracts every `theorem`/`lemma` signature in the target file at the PR merge
base, normalises whitespace and comments, and requires every base signature that still
exists at the head to be **token-identical**. Adding declarations is allowed; deleting one,
weakening its hypothesis, or strengthening its conclusion is a
`statement_tampered` violation. Proof bodies are free to change.

## 4. Sandbox requirements

The kernel check runs in a container with:

* `--network=none` (no DNS, no egress);
* the repository mounted **read-only** at `/src`; the build copy lives in a tmpfs;
* `--memory`, `--cpus`, `--pids-limit`, wall-clock timeout;
* `--read-only` root filesystem, `--cap-drop=ALL`, `--security-opt=no-new-privileges`;
* a non-root user;
* no host secret mounted, no token in the environment.

Only the changed modules and their transitive in-repo imports are elaborated. Mathlib is
restored from a pre-built cache (`lake exe cache get`) before the sandbox starts; the
sandbox itself performs no download.

## 4b. Kernel-level final judgment

A clean compiler exit code is **not** admission evidence. Two additional checks
are mandatory for every declaration in a `verified` pull request:

1. **Sorry detection.** Any transcript containing
   `warning: declaration uses 'sorry'` fails the run even when the compiler
   exits zero (a `sorry` can hide under a helper or a macro).
2. **Axiom audit.** For each theorem/lemma in the changed files the verifier
   appends `#print axioms <decl>` to a copy of the source and requires the
   reported axiom set to be a subset of exactly
   `{propext, Classical.choice, Quot.sound}`. `sorryAx`, `Lean.ofReduceBool`,
   `Lean.trustCompiler` and any user-defined axiom are rejected. Missing
   `#print axioms` output is a failure (fail closed).
3. **Elaborated type audit.** Base and head `ConstantInfo.type` trees are
   extracted with `#rosettalean_type` and compared after erasing binder names,
   source positions and metadata. Token pinning can be fooled by shadowing
   constructs; semantic type equality cannot.

## 4c. Lexical and structural hardening (red-team follow-up)

The static policy is token based, and the tokenizer must therefore neutralise
Lean's own obfuscation layers:

* identifiers are normalised before matching: every segment is unwrapped from
  French quotes (`«sorryAx»`) and the leading `_root_.` prefix is dropped;
* interpolated strings `s!"..."`, `m!"..."`, `f!"..."` are tokenized recursively —
  their `{...}` bodies are code and are scanned as code, not swallowed as an
  opaque string literal;
* forbidden surface: `admit`, `builtin_initialize`, imports of
  `Lean`/`Lean.Elab`/`Lean.Meta`/`Init.System`/`Lake`, and attribute forms
  `@[command_elab]`, `@[term_elab]`, `@[tactic]`, `@[init]`, `@[macro]`,
  `@[elab]`, `@[implemented_by]`, `@[extern]`, `@[csimp]` (including `attribute
  [...]` statements);
* declaration-injection surface: `notation`/`infix*`/`prefix`/`postfix`,
  `include`/`variable`, global `attribute` commands, and declarations that
  shadow core type names (`Nat`, `Type`, `Prop`, ...);
* statement pinning handles `match ... with | ...` inside a type without
  truncating the signature;
* any symbolic link in the diff (mode `120000`) or in the git index is rejected
  unconditionally, and the in-container loader refuses to dereference links;
* mode-only and empty-file diffs still carry the path from the `diff --git`
  header, so protected-path policy cannot be bypassed with a mode change;
* only the `open_sorry` status may leave the `sorry` rule enabled; every other
  dangerous construct remains forbidden there.

## 5. Residual risk

* Lean kernel bugs (e.g. unsound `Quot`/universe bugs) are out of scope; RosettaLean
  inherits the kernel's trust model.
* A proof that is *mathematically* correct but undesirably verbose is not rejected by design;
  the attribution engine instead applies a compression/bloat guard so volume cannot buy
  authorship.
* Repositories that disable stage 4 accept compile-time risk explicitly via a maintainer
  override recorded in the PR thread; the Action still runs stages 1-3 and 5-6.

## Contract v1.1 hardening (round 2)

* PR-head Lean is never executed on the host: compile, #print axioms audit,
  kernel-level type comparison and Proof-DAG/tree extraction run only inside the
  network-disabled Docker sandbox, with a read-only prebuilt RosettaLeanMeta olean mount.
  The driver reuses the sandbox environment sanitizer so tokens and proxies never reach
  the container.
* Forbidden elaboration extensions and resource bombs: [builtin_init],
  [builtin_command_elab], [builtin_term_elab], [builtin_tactic], [builtin_simproc],
  [builtin_dsimproc], dbg_trace, and set_option maxRecDepth / maxHeartbeats /
  maxSynthDepth. The parser rejects them in any attribute or command region.
* Instance and shadowing defense: local instance, scoped instance and priority instances
  are rejected in theorems/, and a curated SHADOWED_BASE_NAMES list (Real, ℝ, Rat, ℚ,
  Complex, ℂ, LE, LT, GE, GT, BEq, OfNat, Add, Mul, Pow, Sub, Div, Neg, Inv, Zero, One,
  HAdd, HMul, HPow, HSub, HDiv, Sup, Inf, Finset, Set, Function, Decidable, Inhabited,
  Nonempty, ...) is rejected at the declaration parser.
* Generated build output is rejected unconditionally: any diff path under .lake, or ending
  in .olean/.ilean/.c/.o/.a/.so/.dylib/.dll, is a hard violation even for maintainers and
  regardless of protected_files.
* The kernel-level type audit compares elaborated Expr types (metadata ignored) of
  declarations present in both base and head inside the sandbox; a short-name-only or
  host-lake fallback is forbidden. Non-zero axiom-probe exits fail the compile stage.
* The RosettaLeanMeta extractor rejects a proof-tree whose outer lambda/letE binders yield
  no structural children: binder stripping is applied before the application-spine walk so
  enabled characterization (for example amgm_two and id_thm) yields non-empty children.

## Round-3 runtime clarifications (normative)

* The verifier image builds from the repository root and ships a prebuilt
  RosettaLeanMeta library at /opt/rosettalean_meta; a host without lake can still
  run kernel type audits and Proof-DAG extraction. The /deps/lean_meta mount is an
  optional override, not a hard requirement.
* Source-tree symlinks and .lake or .lake/packages symlinks remain fatal. Symlinks
  inside the official .lake/packages and .lake/build cache subtrees are skipped;
  Mathlib/batteries ship such entries (batteries/docs/README.md).
* Container git receives safe.directory through GIT_CONFIG_COUNT,
  GIT_CONFIG_KEY_0 and GIT_CONFIG_VALUE_0; host-owned read-only Mathlib mounts are
  therefore not reported as dubious ownership.
* Host caches restored by lake exe cache get are normalised with
  chmod -R a+rX .lake so UID 1000 can read every precompiled .olean.
* The sorry warning matcher accepts single quote, double quote and the Lean 4.36
  backtick form of the declaration-uses-sorry warning.
* SandboxConfig default memory limit is 8g.
* RSI labels default to task:conjecture-rsi and task:refactor-compress. Attribution
  joins linked-issue labels parsed from PR body Closes/Fixes/Resolves references, so
  external contributors cannot escape RSI gates by being unable to label the PR.
