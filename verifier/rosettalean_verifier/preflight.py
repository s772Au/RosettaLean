"""Static admission preflight.

Runs *before* anything is compiled. Two entry points:

* `check_source` - scan a complete Lean file on disk;
* `check_patches` - scan only the added lines of a PR diff (fast path for CI),
  falling back to the full head file when a loader is supplied.

Both produce `Violation` objects carrying file/line/column so the Action can post
a review comment that points at the offending token.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable

from .diff import FilePatch
from .rules import DEFAULT_RULES, RuleSet, Violation, structural_hazards
from .tokenize import Token, tokenize

FileLoader = Callable[[str], "str | None"]


@dataclass
class PreflightReport:
    violations: list[Violation] = field(default_factory=list)
    files_scanned: list[str] = field(default_factory=list)
    lines_scanned: int = 0

    @property
    def ok(self) -> bool:
        return not any(v.severity == "error" for v in self.violations)

    def extend(self, violations: Iterable[Violation]) -> None:
        new = list(violations)
        if not new:
            return
        self.violations.extend(new)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "files_scanned": list(self.files_scanned),
            "lines_scanned": self.lines_scanned,
            "violations": [v.to_dict() for v in self.violations],
        }

    def render(self) -> str:
        return "\n".join(v.render() for v in self.violations)


def _snippet_at(source: str, line: int) -> str:
    lines = source.splitlines()
    if 1 <= line <= len(lines):
        text = lines[line - 1].strip()
        return text[:160]
    return ""


def _scanner_cross_check(
    file: str,
    source: str,
    rule_set: RuleSet,
    tokenizer_violations: list[Violation],
) -> list[Violation]:
    """Compare the tokenizer analysis with an independent text scan.

    The admission rules run on the token stream. If a lexer bug makes code
    invisible (red-team P0: an unterminated interpolation swallowed an `axiom`),
    every rule silently stops firing. The independent scanner in
    :mod:`rosettalean_verifier.textscan` masks comments and literals with its own
    state machine and reports hazardous words; any word it finds that the
    tokenizer did not flag is a scanner disagreement and a hard rejection.
    """
    from .textscan import hazard_hits

    reported_rules = {violation.rule for violation in tokenizer_violations}
    disagreements: list[Violation] = []
    disabled = frozenset(rule_set.disabled_rule_ids)
    for hit in hazard_hits(source, disabled_rules=disabled):
        if hit.rule in reported_rules:
            continue
        disagreements.append(
            Violation(
                rule="scanner_disagreement",
                category="reliability",
                severity="error",
                message=(
                    f"independent scanner found hazardous word {hit.word!r} at line {hit.line} "
                    f"but the token-level rule {hit.rule!r} did not fire; the token stream is "
                    "untrustworthy for this file"
                ),
                remediation=("Rewrite the construct so the file tokenizes normally. This is a "
                             "fail-closed guard against lexer desynchronisation."),
                file=file,
                line=hit.line,
                column=1,
                snippet=_snippet_at(source, hit.line),
            )
        )
    return disagreements
def scan_tokens(
    tokens: Iterable[Token],
    *,
    file: str,
    source: str,
    rule_set: RuleSet,
) -> list[Violation]:
    token_list = list(tokens)
    violations: list[Violation] = []
    for rule, token in rule_set.evaluate(token_list):
        violations.append(
            Violation(
                rule=rule.id,
                category=rule.category,
                severity=rule.severity,
                message=rule.message,
                remediation=rule.remediation,
                file=file,
                line=token.line,
                column=token.col,
                snippet=_snippet_at(source, token.line) or token.value,
            )
        )
    for hazard in structural_hazards(
        token_list,
        forbidden_attributes=rule_set.attribute_blocklist(),
        forbidden_import_prefixes=rule_set.import_blocklist(),
        shadowed_names=rule_set.shadow_blocklist(),
        disabled_rules=frozenset(rule_set.disabled_rule_ids),
    ):
        violations.append(
            Violation(
                rule=hazard.rule,
                category=hazard.category,
                severity="error",
                message=hazard.message,
                remediation=hazard.remediation,
                file=file,
                line=hazard.token.line,
                column=hazard.token.col,
                snippet=_snippet_at(source, hazard.token.line) or hazard.token.value,
            )
        )
    # The lexer could not classify part of the file (unterminated interpolated
    # string). Everything after that point is unscanned, so the file is rejected
    # instead of being graded on the fragment that happened to tokenize.
    for token in token_list:
        if token.kind != "invalid":
            continue
        violations.append(
            Violation(
                rule="tokenizer_error",
                category="reliability",
                severity="error",
                message=(
                    "the Lean tokenizer cannot classify this source from here on "
                    "(unterminated interpolated string); the tail of the file is unscanned"
                ),
                remediation=("Close the interpolated string. Unparsable source is rejected: a scanner "
                             "that cannot see code must not admit it."),
                file=file,
                line=token.line,
                column=token.col,
                snippet=_snippet_at(source, token.line) or token.value[:120],
            )
        )
    return violations


def scan_source(
    file: str,
    source: str,
    *,
    rule_set: RuleSet | None = None,
    start_line: int = 1,
) -> list[Violation]:
    """Scan a complete source file. Line numbers are shifted by *start_line* - 1."""
    rules = rule_set or RuleSet()
    tokens = tokenize(source, include_comments=False)
    violations = scan_tokens(tokens, file=file, source=source, rule_set=rules)
    violations.extend(_scanner_cross_check(file, source, rules, violations))
    if start_line != 1:
        shifted = []
        for violation in violations:
            shifted.append(
                Violation(
                    rule=violation.rule,
                    category=violation.category,
                    severity=violation.severity,
                    message=violation.message,
                    remediation=violation.remediation,
                    file=violation.file,
                    line=violation.line + start_line - 1,
                    column=violation.column,
                    snippet=violation.snippet,
                )
            )
        return shifted
    return violations


def check_source_file(path: str, source: str, *, rule_set: RuleSet | None = None) -> PreflightReport:
    report = PreflightReport()
    report.files_scanned.append(path)
    report.lines_scanned += source.count("\n") + 1
    report.extend(scan_source(path, source, rule_set=rule_set))
    return report


def check_files(
    files: Iterable[tuple[str, str]],
    *,
    rule_set: RuleSet | None = None,
    rule_set_for_path: Callable[[str], RuleSet] | None = None,
) -> PreflightReport:
    report = PreflightReport()
    rules = rule_set or RuleSet()
    for path, source in files:
        local_rules = rule_set_for_path(path) if rule_set_for_path is not None else rules
        report.files_scanned.append(path)
        report.lines_scanned += source.count("\n") + 1
        report.extend(scan_source(path, source, rule_set=local_rules))
    return report


def _scan_patch(patch: FilePatch, rule_set: RuleSet) -> list[Violation]:
    path = patch.display_path
    violations: list[Violation] = []
    if patch.binary and (patch.new_path or "").endswith(".lean"):
        violations.append(
            Violation(
                rule="binary_lean",
                category="conformance",
                severity="error",
                message="a .lean file was replaced by a binary blob",
                remediation="Lean sources are UTF-8 text; restore a textual patch.",
                file=path,
                line=0,
                column=0,
                snippet="<binary>",
            )
        )
        return violations
    for hunk in patch.hunks:
        added = hunk.added_lines
        if not added:
            continue
        # Tokenize the hunk's added lines as one unit so a construct may legally
        # be split over several consecutive lines; map local line numbers back
        # to the line numbers in the new file.
        joined = "\n".join(text for _, text in added)
        tokens = tokenize(joined, include_comments=False)
        line_map = [line for line, _ in added]
        for rule, token in rule_set.evaluate(tokens):
            actual = line_map[token.line - 1] if 1 <= token.line <= len(line_map) else line_map[-1]
            violations.append(
                Violation(
                    rule=rule.id,
                    category=rule.category,
                    severity=rule.severity,
                    message=rule.message,
                    remediation=rule.remediation,
                    file=path,
                    line=actual,
                    column=token.col,
                    snippet=added[min(max(token.line - 1, 0), len(added) - 1)][1].strip()[:160],
                )
            )
    return violations


def check_patches(
    patches: list[FilePatch],
    *,
    rule_set: RuleSet | None = None,
    rule_set_for_path: Callable[[str], RuleSet] | None = None,
    head_loader: FileLoader | None = None,
) -> PreflightReport:
    """Scan added lines of Lean patches; optionally re-scan the full head files.

    `rule_set_for_path` lets callers relax exactly one rule for a file whose
    paired narrative is legitimately `open_sorry` (see pairs.open_sorry_lean_paths),
    without weakening the scan for any other file.
    """
    rules = rule_set or RuleSet()
    report = PreflightReport()
    for patch in patches:
        # Only Lean sources are scanned for code-level rules. Narrative .md edits in
        # the same PR may legitimately quote sorry/axiom; path policy is enforced
        # independently by stage_path_policy for every file type.
        if not any((touched or "").endswith(".lean") for touched in patch.touched_paths):
            continue
        path = patch.new_path or patch.old_path or patch.display_path
        local_rules = rule_set_for_path(path) if rule_set_for_path is not None else rules
        for touched in patch.touched_paths:
            if not touched.endswith(".lean"):
                continue
            if touched not in report.files_scanned:
                report.files_scanned.append(touched)
        report.extend(_scan_patch(patch, local_rules))
        if head_loader is not None:
            head_path = patch.new_path
            if head_path and head_path.endswith(".lean"):
                head_text = head_loader(head_path)
                if head_text is not None:
                    report.lines_scanned += head_text.count("\n") + 1
                    report.extend(scan_source(head_path, head_text, rule_set=local_rules))
    return report


def check_lean_extensions(paths: Iterable[str]) -> list[Violation]:
    """Reject case tricks such as '.Lean' files on case-insensitive filesystems."""
    violations: list[Violation] = []
    for path in paths:
        if path.lower().endswith(".lean") and not path.endswith(".lean"):
            violations.append(
                Violation(
                    rule="extension_case",
                    category="path_policy",
                    severity="error",
                    message=f"non-canonical Lean extension in {path!r}",
                    remediation="Use the lowercase '.lean' extension.",
                    file=path,
                    line=0,
                    column=0,
                    snippet=path,
                )
            )
    return violations


DEFAULT_RULESET = RuleSet(DEFAULT_RULES)  # type: ignore[arg-type]
