# RosettaLean Protocol Specification (v1.0)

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

Field `schema_version` is `"1.0"`. Any breaking change bumps the major version; tooling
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
