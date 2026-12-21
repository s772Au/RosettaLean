"""Paired `.lean` / `.md` conformance checks.

Implements [spec/paired-files.md] as executable rules: every Lean module needs a
sibling Markdown narrative, the frontmatter must validate, the generated
contributor block must be sorted, the status must not be downgraded, and the
declared trajectory hash must match the trajectory artifact when both are part of
the same change.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .frontmatter import parse_frontmatter_text
from .manifest import Manifest
from .preflight import scan_source
from .rules import RuleSet, Violation
from .schema import check_schema, validate

FileLoader = Callable[[str], "str | None"]


@dataclass
class PairPaths:
    domain: str
    name: str
    lean_path: str
    doc_path: str

    @property
    def id_suffix(self) -> str:
        return f"{self.domain}.{self.name}"


@dataclass
class PairReport:
    violations: list[Violation] = field(default_factory=list)
    pairs_checked: int = 0

    @property
    def ok(self) -> bool:
        return not any(v.severity == "error" for v in self.violations)

    def extend(self, violations: list[Violation]) -> None:
        self.violations.extend(violations)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "pairs_checked": self.pairs_checked,
            "violations": [v.to_dict() for v in self.violations],
        }


_FRONTMATTER_SCHEMA: dict | None = None


def frontmatter_schema() -> dict:
    global _FRONTMATTER_SCHEMA
    if _FRONTMATTER_SCHEMA is None:
        from .manifest import schema_path

        path = schema_path().parent / "frontmatter.schema.json"
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        check_schema(data)
        _FRONTMATTER_SCHEMA = data
    return _FRONTMATTER_SCHEMA


def pair_paths_from_lean(lean_path: str) -> PairPaths:
    normalized = lean_path.replace("\\", "/").strip("/")
    if not normalized.endswith(".lean"):
        raise ValueError(f"not a Lean file: {lean_path!r}")
    stem = normalized[: -len(".lean")]
    parts = stem.split("/")
    if len(parts) != 3 or any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"paired files must live under <root>/<domain>/<name>.lean, got {lean_path!r}")
    domain = parts[-2]
    name = parts[-1]
    return PairPaths(domain=domain, name=name, lean_path=normalized, doc_path=stem + ".md")


def doc_path_for_lean(lean_path: str) -> str:
    return pair_paths_from_lean(lean_path).doc_path


def discover_pairs(root: str | Path, theorems_root: str) -> list[PairPaths]:
    base = Path(root) / theorems_root
    if not base.is_dir():
        return []
    found: list[PairPaths] = []
    for lean in sorted(base.rglob("*.lean")):
        rel = lean.relative_to(root).as_posix()
        try:
            found.append(pair_paths_from_lean(rel))
        except ValueError:
            continue
    return found


def _v(rule: str, message: str, remediation: str, file: str, line: int = 0, snippet: str = "") -> Violation:
    return Violation(
        rule=rule,
        category="conformance",
        severity="error",
        message=message,
        remediation=remediation,
        file=file,
        line=line,
        column=0,
        snippet=snippet,
    )


def validate_frontmatter(
    mapping: dict,
    *,
    doc_path: str,
    expected_lean: str | None,
    manifest: Manifest,
) -> list[Violation]:
    """Schema + semantic validation of one frontmatter mapping."""
    violations: list[Violation] = []
    schema = frontmatter_schema()
    for err in validate(mapping, schema):
        violations.append(
            _v("frontmatter_schema", f"frontmatter invalid: {err}", "Fix the frontmatter to match the schema.", doc_path)
        )
    if "trajectory_hash" in mapping and isinstance(mapping["trajectory_hash"], str):
        value = mapping["trajectory_hash"]
        if value and not value.startswith("sha256:"):
            violations.append(
                _v("trajectory_hash_format", "trajectory_hash must be 'sha256:<hex>'", "Regenerate the pair.", doc_path)
            )
    if expected_lean is not None:
        declared = str(mapping.get("lean_file", ""))
        if declared.replace("\\", "/").strip("/") != expected_lean:
            violations.append(
                _v(
                    "lean_file_mismatch",
                    f"lean_file declares {declared!r} but the pair lives at {expected_lean!r}",
                    "Point lean_file at the sibling file or move the pair.",
                    doc_path,
                )
            )
        token = f"{expected_lean.rsplit('/', 2)[-2]}.{Path(expected_lean).stem}"
        theorem_id = str(mapping.get("id", ""))
        if theorem_id and not theorem_id.endswith(token):
            violations.append(
                _v(
                    "id_mismatch",
                    f"id {theorem_id!r} does not end with the path-derived id {token!r}",
                    "Ids must be stable and derived from <domain>.<name>.",
                    doc_path,
                )
            )
        elif theorem_id and not theorem_id.startswith(manifest.project_name + "."):
            violations.append(
                _v(
                    "id_prefix",
                    f"id {theorem_id!r} is not namespaced under project {manifest.project_name!r}",
                    "Prefix the id with the project name from rosettalean.toml.",
                    doc_path,
                )
            )
    contributors = mapping.get("contributors")
    if isinstance(contributors, list):
        last_score: float | None = None
        last_name = ""
        handles: set[str] = set()
        for idx, item in enumerate(contributors):
            if not isinstance(item, dict):
                continue
            score = item.get("score")
            name = str(item.get("name", ""))
            handle = item.get("handle")
            if isinstance(handle, str):
                if handle.casefold() in handles:
                    violations.append(
                        _v("contributors_duplicate", f"duplicate contributor handle {handle!r}", "Regenerate the block.", doc_path)
                    )
                handles.add(handle.casefold())
            if isinstance(score, (int, float)):
                if last_score is not None:
                    if float(score) > last_score + 1e-9:
                        violations.append(
                            _v(
                                "contributors_unsorted",
                                f"contributor {name!r} at index {idx} has score {score} but is listed after {last_score}",
                                "Contributors are generated in descending score order; regenerate the block.",
                                doc_path,
                            )
                        )
                    elif abs(float(score) - last_score) <= 1e-9 and name.casefold() < last_name.casefold():
                        violations.append(
                            _v(
                                "contributors_tie_order",
                                f"tie between {last_name!r} and {name!r} is not in name order",
                                "Sort equal scores by casefolded name.",
                                doc_path,
                            )
                        )
                last_score = float(score)
                last_name = name
    if manifest.include_joint_attribution:
        joint = mapping.get("joint_attribution")
        if joint is not None and str(joint) != manifest.joint_attribution:
            violations.append(
                _v(
                    "joint_attribution_mismatch",
                    f"joint_attribution {joint!r} differs from rosettalean.toml {manifest.joint_attribution!r}",
                    "Copy the value from rosettalean.toml [project].joint_attribution.",
                    doc_path,
                )
            )
    status = mapping.get("status")
    if status == "verified":
        thash = mapping.get("trajectory_hash")
        if not isinstance(thash, str) or not thash:
            violations.append(
                _v(
                    "trajectory_hash_missing",
                    "status is 'verified' but trajectory_hash is empty",
                    "Attach the trajectory JSONL that produced the proof and record its sha256.",
                    doc_path,
                )
            )
    return violations


def _normalize_repo_path(path: str) -> str:
    return path.replace("\\", "/").strip("/")


def _trajectory_hash(path: Path) -> str | None:
    if not path.is_file():
        return None
    data = path.read_bytes()
    return "sha256:" + hashlib.sha256(data).hexdigest()


def check_document(
    *,
    doc_path: str,
    text: str,
    lean_source: str | None,
    manifest: Manifest,
    root: Path | None = None,
) -> list[Violation]:
    """Full conformance check for a single pair (used by `pairs` command and CI)."""
    violations: list[Violation] = []
    parsed = parse_frontmatter_text(text)
    for err in parsed.errors:
        violations.append(_v("frontmatter_invalid", f"cannot parse frontmatter: {err}", "Fix the YAML delimiters.", doc_path))
    if parsed.errors:
        return violations
    expected_lean = None
    try:
        expected_lean = pair_paths_from_lean(doc_path.replace(".md", ".lean")).lean_path
    except ValueError:
        pass
    violations.extend(
        validate_frontmatter(parsed.mapping, doc_path=doc_path, expected_lean=expected_lean, manifest=manifest)
    )
    if lean_source is not None:
        status = parsed.mapping.get("status")
        # P1-07: an `open_sorry` module is *allowed* to contain a sorry while the
        # proof is being written; every dangerous rule (sorryAx, axiom, native_decide,
        # IO, unsafe...) still applies. A `verified` module allows nothing.
        base_rules = manifest.rule_set()
        if status == "open_sorry":
            merged = tuple(dict.fromkeys(base_rules.disabled_rule_ids + ("sorry",)))
            rule_set = RuleSet(
                rules=base_rules.rules,
                extra_forbidden_identifiers=base_rules.extra_forbidden_identifiers,
                extra_forbidden_namespaces=base_rules.extra_forbidden_namespaces,
                extra_forbidden_attributes=base_rules.extra_forbidden_attributes,
                extra_forbidden_import_prefixes=base_rules.extra_forbidden_import_prefixes,
                extra_shadowed_names=base_rules.extra_shadowed_names,
                disabled_rule_ids=merged,
            )
        else:
            rule_set = base_rules
        source_violations = scan_source(expected_lean or doc_path, lean_source, rule_set=rule_set)
        violations.extend(source_violations)
        if status == "verified" and any(
            v.rule in ("sorry", "sorryAx", "axiom", "native_decide") for v in source_violations
        ):
            violations.append(
                _v(
                    "status_contradiction",
                    "status is 'verified' but the Lean source still contains a placeholder/axiom",
                    "Regenerate status from the admission report.",
                    doc_path,
                )
            )
    thash = parsed.mapping.get("trajectory_hash")
    if root is not None and isinstance(thash, str) and thash:
        try:
            pair = pair_paths_from_lean(doc_path.replace(".md", ".lean"))
        except ValueError:
            pair = None
        if pair is not None:
            trajectory = root / manifest.trajectory_root / pair.domain / f"{pair.name}.jsonl"
            actual = _trajectory_hash(trajectory)
            if actual is not None and actual != thash:
                violations.append(
                    _v(
                        "trajectory_hash_mismatch",
                        f"declared {thash} but {trajectory.relative_to(root).as_posix()} hashes to {actual}",
                        "Recompute the hash from the committed trajectory bytes.",
                        doc_path,
                    )
                )
    return violations


def check_repository(root: str | Path, manifest: Manifest, *, loader: FileLoader | None = None) -> PairReport:
    """Check the whole repository's paired files."""
    root_path = Path(root)
    report = PairReport()
    pairs = discover_pairs(root_path, manifest.theorems_root)
    discovered = {pair.lean_path for pair in pairs}
    for file in sorted((root_path / manifest.theorems_root).rglob("*.lean")):
        rel = file.relative_to(root_path).as_posix()
        if rel not in discovered:
            report.violations.append(_v(
                "pair_layout", f"invalid pair path {rel!r}",
                "Place the module at <root>/<domain>/<name>.lean.", rel,
            ))

    def default_loader(rel: str) -> str | None:
        candidate = root_path / rel
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
        return None

    load = loader or default_loader

    for pair in pairs:
        report.pairs_checked += 1
        doc_text = load(pair.doc_path)
        lean_text = load(pair.lean_path)
        if doc_text is None:
            report.extend(
                [
                    _v(
                        "pair_missing",
                        f"Lean module {pair.lean_path!r} has no paired narrative {pair.doc_path!r}",
                        "Create the paired .md with frontmatter, or remove the orphan module.",
                        pair.doc_path,
                    )
                ]
            )
            continue
        if lean_text is None:
            report.extend(
                [_v("pair_orphan_doc", f"narrative {pair.doc_path!r} has no Lean module", "Restore the .lean file.", pair.doc_path)]
            )
            continue
        report.extend(
            check_document(doc_path=pair.doc_path, text=doc_text, lean_source=lean_text, manifest=manifest, root=root_path)
        )

    # Narratives without a Lean module are orphans too (the directory scan above
    # only walks .lean files, so this second pass catches them).
    base = root_path / manifest.theorems_root
    if base.is_dir():
        for doc_file in sorted(base.rglob("*.md")):
            # Documentation files (README.md and friends) are not paired narratives.
            if doc_file.name.casefold() in ("readme.md", "index.md", "contributing.md"):
                continue
            rel = doc_file.relative_to(root_path).as_posix()
            lean_rel = rel[: -len(".md")] + ".lean"
            if load(lean_rel) is not None:
                continue
            if any(violation.file == rel for violation in report.violations):
                continue
            report.violations.append(
                _v(
                    "pair_orphan_doc",
                    f"narrative {rel!r} has no Lean module",
                    "Restore the .lean file or remove the orphan narrative.",
                    rel,
                )
            )
    return report


def open_sorry_lean_paths(patches, *, loader: FileLoader, manifest: Manifest) -> set[str]:
    """Return changed Lean paths whose paired narrative declares status open_sorry."""
    from .diff import changed_lean_files

    allowed: set[str] = set()
    for patch in changed_lean_files(patches):
        lean_path = _normalize_repo_path(patch.new_path or patch.old_path or "")
        if not lean_path.endswith(".lean") or manifest.is_registration_file(lean_path):
            continue
        try:
            doc_path = doc_path_for_lean(lean_path)
        except ValueError:
            continue
        text = loader(doc_path)
        if not text:
            continue
        parsed = parse_frontmatter_text(text)
        if parsed.ok and parsed.mapping.get("status") == "open_sorry":
            allowed.add(lean_path)
    return allowed


def check_pr(
    patches,
    *,
    loader: FileLoader,
    manifest: Manifest,
    base_loader: FileLoader | None = None,
    protected_patterns: list[str] | None = None,
) -> PairReport:
    """Check pair conformance for a pull-request diff."""
    from .diff import changed_lean_files, changed_pairs

    report = PairReport()
    lean_changed, docs_changed = changed_pairs(patches)
    lean_set = set(lean_changed)
    doc_set = set(docs_changed)
    checked_pairs: set[str] = set()

    def _record_pair(stem: str) -> None:
        if stem not in checked_pairs:
            checked_pairs.add(stem)
            report.pairs_checked += 1

    seen_lean: set[str] = set()
    for patch in changed_lean_files(patches):
        path = patch.new_path or patch.old_path
        if not path:
            continue
        norm = _normalize_repo_path(path)
        if not norm.endswith(".lean") or norm in seen_lean:
            continue
        seen_lean.add(norm)
        if manifest.is_registration_file(norm):
            # P1-07: the manifest may whitelist root-level registration entry points
            # (theorems.lean / OpenPolymath.lean) that import the module tree.
            continue
        if not norm.startswith(manifest.theorems_root + "/"):
            report.violations.append(
                _v(
                    "outside_theorems_root",
                    f"{norm!r} is outside the configured theorems root {manifest.theorems_root!r}",
                    "Mathematics lives under the paired-file tree; move the module there.",
                    norm,
                )
            )
            continue
        try:
            pair = pair_paths_from_lean(norm)
        except ValueError:
            report.violations.append(
                _v(
                    "pair_layout",
                    f"{norm!r} does not follow <root>/<domain>/<name>.lean",
                    "Use a single domain directory and a stable module name.",
                    norm,
                )
            )
            continue
        _record_pair(norm[: -len(".lean")])
        if pair.doc_path not in doc_set:
            report.violations.append(
                _v(
                    "pair_not_updated",
                    f"Lean module {norm!r} changed but its paired narrative {pair.doc_path!r} is not updated",
                    "Regenerate the narrative from the new Proof DAG and commit both files.",
                    pair.doc_path,
                )
            )

    seen_docs: set[str] = set()
    for doc in docs_changed:
        if not doc.startswith(manifest.theorems_root + "/") or not doc.endswith(".md"):
            continue
        if doc in seen_docs:
            continue
        seen_docs.add(doc)
        stem = doc[: -len(".md")]
        _record_pair(stem)
        lean_peer = stem + ".lean"
        if lean_peer not in lean_set:
            report.violations.append(
                _v(
                    "pair_orphan_update",
                    f"narrative {doc!r} changed without its Lean module {lean_peer!r}",
                    "Update the Lean module and the narrative in the same change.",
                    doc,
                )
            )
        text = loader(doc)
        if text is None:
            report.violations.append(
                _v("pair_missing_head", f"cannot read changed narrative {doc!r} at PR head", "Push the file or fix permissions.", doc)
            )
            continue
        lean_path = doc[: -len(".md")] + ".lean"
        lean_text = loader(lean_path)
        report.extend(check_document(doc_path=doc, text=text, lean_source=lean_text, manifest=manifest))
        parsed = parse_frontmatter_text(text)
        if base_loader is not None and parsed.ok:
            base_text = base_loader(doc)
            if base_text:
                base_parsed = parse_frontmatter_text(base_text)
                if base_parsed.ok:
                    base_status = base_parsed.mapping.get("status")
                    head_status = parsed.mapping.get("status")
                    if base_status == "verified" and head_status == "open_sorry":
                        report.violations.append(
                            _v(
                                "status_downgrade",
                                f"{doc!r} is downgraded from 'verified' to 'open_sorry'",
                                "Downgrades are forbidden; a verified module keeps its full proof.",
                                doc,
                            )
                        )
    return report
