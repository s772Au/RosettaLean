"""Declaration parsing and theorem-statement pinning.

A contributor never needs to change a theorem's *statement* to fill in a proof.
Allowing statement edits would let a worker "prove" a weakened theorem while the
paired Markdown still describes the original result. The verifier therefore
snapshots the token-normalised signatures of the target file at the PR merge base
and requires every still-present theorem/lemma to be token-identical at the PR
head.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from .rules import Violation
from .tokenize import Token, code_tokens, tokenize

OPEN_BRACKETS = {"(", "[", "{", "⦃", "⟨"}
CLOSE_BRACKETS = {")", "]", "}", "⦄", "⟩"}

DECL_STARTERS = {
    "theorem",
    "lemma",
    "def",
    "abbrev",
    "instance",
    "structure",
    "class",
    "inductive",
    "coinductive",
    "axiom",
    "opaque",
    "example",
    "constant",
    "universe",
    "variable",
    "variables",
    "parameter",
    "parameters",
    "open",
    "attribute",
    "import",
    "namespace",
    "section",
    "end",
    "noncomputable",
    "private",
    "protected",
    "partial",
    "unsafe",
    "mutual",
    "deriving",
    "set_option",
    "local",
    "scoped",
    "macro",
    "elab",
    "syntax",
    "notation",
    "infix",
    "prefix",
    "postfix",
    "initialize",
}

SIGNATURE_TERMINATORS = {":=", "|"}
SIGNATURE_TERMINATOR_IDENTS = {"where", "deriving", "termination_by", "decreasing_by"}


@dataclass(frozen=True)
class Declaration:
    """A top-level Lean declaration located in a source file."""

    kind: str
    name: str
    line: int
    end_line: int
    signature_tokens: tuple[str, ...]
    signature_text: str
    body_started: bool

    @property
    def fingerprint(self) -> str:
        payload = self.kind + "\x1f" + " ".join(self.signature_tokens)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SignatureSnapshot:
    declarations: dict[str, Declaration]
    file: str

    @classmethod
    def from_source(cls, source: str, *, file: str = "<memory>", include_defs: bool = False) -> "SignatureSnapshot":
        decls = parse_declarations(source, include_defs=include_defs)
        return cls(declarations={d.name: d for d in decls if d.kind in _SNAPSHOT_KINDS or include_defs}, file=file)

    def fingerprint(self, name: str) -> str | None:
        decl = self.declarations.get(name)
        return decl.fingerprint if decl else None

    def names(self) -> list[str]:
        return sorted(self.declarations)

    def digest(self) -> str:
        payload = "\n".join(f"{d.name}:{d.fingerprint}" for d in sorted(self.declarations.values(), key=lambda d: d.name))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


_SNAPSHOT_KINDS = {"theorem", "lemma"}


def _declaration_end(tokens: list[Token], start: int) -> tuple[int, bool]:
    """Return (index of last signature token, body_started) for a declaration."""
    depth = 0
    body_started = False
    last_sig = start
    idx = start
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.kind == "sym":
            if tok.value in OPEN_BRACKETS:
                depth += 1
            elif tok.value in CLOSE_BRACKETS:
                depth = max(0, depth - 1)
            elif depth == 0 and tok.value in SIGNATURE_TERMINATORS:
                return idx, True
        elif tok.kind == "ident" and depth == 0:
            if tok.value in SIGNATURE_TERMINATOR_IDENTS:
                return idx, True
            if idx > start and tok.value in DECL_STARTERS:
                return idx - 1, False
        elif tok.kind == "cmd":
            return idx - 1, body_started
        last_sig = idx
        idx += 1
    return len(tokens) - 1, body_started


def _body_end(tokens: list[Token], start: int) -> int:
    """Heuristic end index of a declaration body (used for blame ranges)."""
    depth = 0
    idx = start
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.kind == "sym":
            if tok.value in OPEN_BRACKETS:
                depth += 1
            elif tok.value in CLOSE_BRACKETS:
                depth = max(0, depth - 1)
        elif tok.kind == "ident" and depth == 0 and idx > start and tok.value in DECL_STARTERS:
            return idx - 1
        elif tok.kind == "cmd" and depth == 0 and idx > start:
            return idx - 1
        idx += 1
    return len(tokens) - 1


def _qualified(namespaces: list[str], name: str) -> str:
    prefix = ".".join(namespaces)
    return f"{prefix}.{name}" if prefix else name


def parse_declarations(source: str, *, include_defs: bool = False) -> list[Declaration]:
    """Parse top-level declarations with their namespace-qualified names and
    token-normalised signatures."""
    tokens = code_tokens(tokenize(source))
    decls: list[Declaration] = []
    # Stack of open scopes; True marks a namespace (which prefixes names),
    # False marks a section (which does not).
    scope_stack: list[tuple[str, bool]] = []
    namespaces: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.kind == "ident" and tok.value == "namespace":
            name_idx = i + 1
            if name_idx < len(tokens) and tokens[name_idx].kind == "ident":
                scope_stack.append((tokens[name_idx].value, True))
                namespaces.append(tokens[name_idx].value)
                i = name_idx + 1
                continue
            scope_stack.append(("", True))
            i += 1
            continue
        if tok.kind == "ident" and tok.value == "section":
            scope_stack.append(("", False))
            i += 1
            continue
        if tok.kind == "ident" and tok.value == "end":
            name_idx = i + 1
            if scope_stack:
                _, is_namespace = scope_stack.pop()
                if is_namespace and namespaces:
                    namespaces.pop()
            i = name_idx + 1 if name_idx < len(tokens) and tokens[name_idx].kind == "ident" else i + 1
            continue
        if tok.kind == "ident" and (tok.value in _SNAPSHOT_KINDS or (include_defs and tok.value == "def")):
            name_idx = i + 1
            if name_idx >= len(tokens):
                break
            name_tok = tokens[name_idx]
            if name_tok.kind != "ident":
                i += 1
                continue
            sig_end, body_started = _declaration_end(tokens, name_idx)
            if sig_end >= len(tokens) - 1:
                body_end = len(tokens) - 1
            else:
                body_end = _body_end(tokens, sig_end + 1)
            # The terminator (':=', '|', 'where', ...) marks the start of the body
            # and is therefore not part of the pinned signature.
            sig_tokens = tuple(t.value for t in tokens[name_idx : sig_end if body_started else sig_end + 1])
            last_tok = tokens[body_end]
            decls.append(
                Declaration(
                    kind=tok.value,
                    name=_qualified(namespaces, name_tok.value),
                    line=tok.line,
                    end_line=last_tok.line,
                    signature_tokens=sig_tokens,
                    signature_text=" ".join(sig_tokens),
                    body_started=body_started,
                )
            )
            i = body_end + 1
            continue
        i += 1
    return decls


def _snippet(text: str, line: int) -> str:
    lines = text.splitlines()
    if 1 <= line <= len(lines):
        return lines[line - 1].strip()
    return ""


def _first_token_difference(a: tuple[str, ...], b: tuple[str, ...]) -> tuple[int, str, str]:
    for idx in range(max(len(a), len(b))):
        left = a[idx] if idx < len(a) else "<end>"
        right = b[idx] if idx < len(b) else "<end>"
        if left != right:
            return idx, left, right
    return 0, "", ""


def compare_signatures(
    base_source: str,
    head_source: str,
    *,
    file: str,
    include_defs: bool = False,
) -> list[Violation]:
    """Return pinning violations when a statement changed between base and head."""
    base = {d.name: d for d in parse_declarations(base_source, include_defs=include_defs)}
    head = {d.name: d for d in parse_declarations(head_source, include_defs=include_defs)}
    violations: list[Violation] = []

    for name, base_decl in sorted(base.items()):
        head_decl = head.get(name)
        if head_decl is None:
            violations.append(
                Violation(
                    rule="statement_removed",
                    category="pinning",
                    severity="error",
                    message=f"declaration {name!r} existed at the merge base but is gone at the PR head",
                    remediation=(
                        "Restore the declaration. Removing a target theorem is never required to "
                        "complete a proof; if it is genuinely obsolete, a maintainer must approve "
                        "the deletion explicitly."
                    ),
                    file=file,
                    line=base_decl.line,
                    column=0,
                    snippet=_snippet(base_source, base_decl.line),
                )
            )
            continue
        if base_decl.signature_tokens != head_decl.signature_tokens:
            idx, left, right = _first_token_difference(base_decl.signature_tokens, head_decl.signature_tokens)
            violations.append(
                Violation(
                    rule="statement_tampered",
                    category="pinning",
                    severity="error",
                    message=(
                        f"statement of {name!r} changed at token {idx}: {left!r} -> {right!r}"
                    ),
                    remediation=(
                        "Statements are pinned: only the proof body may change. Revert the signature "
                        "to the merge-base version and prove exactly that statement."
                    ),
                    file=file,
                    line=head_decl.line,
                    column=0,
                    snippet=_snippet(head_source, head_decl.line),
                )
            )
    return violations


def statement_digest(source: str) -> str:
    """sha256 over the sorted declaration fingerprints of a source file."""
    decls = parse_declarations(source)
    payload = "\n".join(f"{d.name}:{d.fingerprint}" for d in sorted(decls, key=lambda d: d.name))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
