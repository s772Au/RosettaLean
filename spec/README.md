# RosettaLean Protocol Specification (v1.1)

RosettaLean is a *protocol and tooling layer*, not a corpus. Downstream repositories
(such as OpenPolymath) own their mathematics; this specification defines the machine
contract that lets independent, zero-server tools reason about those repositories.

Everything in this directory is normative unless marked **informative**.

## Normative artifacts

| Artifact | Purpose |
| --- | --- |
| [schemas/rosettalean.schema.json](schemas/rosettalean.schema.json) | JSON Schema for the decoded `rosettalean.toml` manifest |
| [schemas/frontmatter.schema.json](schemas/frontmatter.schema.json) | JSON Schema for the YAML frontmatter of every paired `.md` |
| [schemas/dag.schema.json](schemas/dag.schema.json) | JSON Schema for the Proof DAG emitted by `lean_meta` |
| [schemas/trajectory.schema.json](schemas/trajectory.schema.json) | JSONL record schema for reproducible trajectories |
| [paired-files.md](paired-files.md) | Paired `.lean`/`.md` mapping and attribution ordering rules |
| [claim-protocol.md](claim-protocol.md) | `/claim` issue lock protocol used by distributed workers |
| [security.md](security.md) | Zero-trust admission rules for externally submitted Lean patches |
| [rosettalean.example.toml](rosettalean.example.toml) | Valid, fully commented reference manifest |

## Frozen contract v1.1 (additive to v1.0; single source of truth)

Both RosettaLean and downstream repositories (OpenPolyMath) pin the following
interface. Changes require a protocol major-version bump.

1. **Toolchain.** Every repository declares `[lean].toolchain = "leanprover/lean4:v4.36.0"`
   and `lean-toolchain` must contain the same string; `lean_meta/lean-toolchain` in
   this repository pins the same release.
2. **Manifest** (`spec/schemas/rosettalean.schema.json`): `[project]` (with
   `joint_attribution`), `[paths]` (`theorems_root` plus optional
   `registration_files`, default `["theorems.lean", "OpenPolymath.lean"]`),
   `[lean]` (`toolchain`, `mathlib_revision`), `[claims]` (`ttl_hours` default 2,
   `max_active_claims_per_user` default 3) and `[rsi]` (`min_compression_gain`
   default 0.15, `require_cross_branch_bridge` default true,
   `max_human_anchor_distance` default 2, `trivial_identity_policy`).
3. **Frontmatter** (`spec/schemas/frontmatter.schema.json`): `schema_version: 1`,
   `id`, `lean_file`, `status` (`verified` | `open_sorry`), `source_ref`,
   `dependencies`, `contributors` (personal authors, descending score),
   `joint_attribution` (required; rendered after the personal authors in
   documents and `AUTHORS.md`), `trajectory_hash`.
4. **Action interface** (`action/action.yml`): input `mode` with exactly
   `verify` | `claim` | `claim-gc` | `attribution-sync`; outputs `verdict`,
   `checked`, `sorry-count`, `changed-paths`; input `sandbox` limited to
   `docker` | `auto` | `local` (default `docker`) and `allow-local` default
   `"false"`.
5. **CLI subcommands.** The worker CLI implements `init`, `run`,
   `verify-local`, `translate` and `status`; downstream documentation targets
   exactly this surface.
6. **Verifier rule extensions** (additive in v1.1). The optional `[verifier]`
   table carries `forbidden_identifiers`, `forbidden_namespaces`,
   `forbidden_attributes`, `forbidden_import_prefixes`, `shadowed_names` and
   `disabled_rule_ids` (all default `[]`). They extend/relax the built-in
   admission rule set without patching the verifier, and are applied by
   `rosettalean-verify preflight`, `rosettalean-verify pr`, the paired-file
   check and the Action. A rule that the token stream cannot see is never
   accepted: an unterminated interpolated string produces `tokenizer_error`,
   and a disagreement with the independent text scanner produces
   `scanner_disagreement`.

## Conformance levels

* **Manifest conformance** - `rosettalean.toml` validates against the manifest schema.
* **Pair conformance** - every `.lean` file under `paths.theorems_root` has a sibling `.md`
  whose frontmatter validates and whose `lean_file` resolves to that `.lean` file.
* **Admission conformance** - a PR passes the static preflight, the kernel-level sandbox
  compilation and the pinned-signature check described in [security.md](security.md).
* **Attribution conformance** - the contributor block is byte-for-byte the output of the
  attribution engine for the DAG of the current commit, sorted by descending score and
  terminated by the project joint attribution line.

## Versioning

The manifest uses `schema_version = "1.0"`. Paired frontmatter uses the integer `schema_version: 1`. Any breaking change bumps the major version; tooling
MUST refuse manifests whose major version it does not implement. Additive, optional fields
are permitted within a major version and are listed here when introduced.

## Validation

```bash
# Validate a manifest (schema + semantic invariants)
rosettalean-verify manifest --config rosettalean.toml

# Validate a whole repository's paired files
rosettalean-verify pairs --config rosettalean.toml --root .

# Validate one JSON document under a JSON Schema
rosettalean-verify schema spec/schemas/frontmatter.schema.json path/to/document.json

# Build a retrieval corpus and align a statement against it
rosettalean-translate build-index --root . --out index.jsonl
rosettalean-translate alignment --statement "..." --index index.jsonl
```

The verifier ships a dependency-free JSON Schema validator supporting the subset used by
these documents (`type`, `const`, `enum`, `required`, `properties`,
`additionalProperties`, `items`, `minItems`, `minLength`, `maxLength`, `minimum`,
`maximum`, `pattern`, `oneOf`, `format` for `date-time`/`uri`). This subset is closed:
schemas that use keywords outside it are rejected, so the protocol cannot silently drift.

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
