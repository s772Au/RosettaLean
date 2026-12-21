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

import json

from .rules import Violation
from .tokenize import Token, code_tokens, normalize_identifier, tokenize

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
    """Return (index of last signature token, body_started) for a declaration.

    The single hard part is distinguishing a *pattern-matching* `|` from the
    declaration terminator `|`. A theorem can state `match x with | ...` directly
    at depth zero, and treating that `|` as the end of the signature would freeze
    an empty signature and let an attacker rewrite the statement behind it. Once
    a depth-zero `match` has been seen, `|` is therefore part of the statement.
    """
    depth = 0
    body_started = False
    in_match = False
    idx = start
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.kind == "sym":
            if tok.value in OPEN_BRACKETS:
                depth += 1
            elif tok.value in CLOSE_BRACKETS:
                depth = max(0, depth - 1)
            elif depth == 0 and tok.value in SIGNATURE_TERMINATORS:
                if tok.value == "|" and in_match:
                    idx += 1
                    continue
                return idx, True
        elif tok.kind == "ident" and depth == 0:
            if tok.value == "match":
                in_match = True
            elif tok.value in SIGNATURE_TERMINATOR_IDENTS:
                return idx, True
            elif idx > start and tok.value in DECL_STARTERS:
                return idx - 1, False
        elif tok.kind == "cmd":
            return idx - 1, body_started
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


def parse_declarations(
    source: str,
    *,
    include_defs: bool = False,
    kinds: frozenset[str] | set[str] | None = None,
) -> list[Declaration]:
    """Parse top-level declarations with their namespace-qualified names and
    token-normalised signatures.

    *kinds* selects which declaration keywords are collected (default: theorems and
    lemmas, plus `def` when *include_defs* is set). The kernel axiom audit passes a
    wider set so that a `def`/`axiom`/`instance` cannot hide a placeholder proof
    from the `#print axioms` audit."""
    tokens = code_tokens(tokenize(source))
    selected_kinds = (
        frozenset(kinds)
        if kinds is not None
        else (_SNAPSHOT_KINDS | {"def"} if include_defs else _SNAPSHOT_KINDS)
    )
    decls: list[Declaration] = []
    # Stack of open scopes; True marks a namespace (which prefixes names),
    # False marks a section (which does not). Dotted namespaces are pushed
    # segment by segment (namespace Outer.Inner -> [Outer, Inner]) so a bare
    # "end Inner" only closes the Inner segment and keeps Outer alive.
    scope_stack: list[tuple[str, bool]] = []

    def namespace_prefix() -> str:
        return ".".join(name for name, is_namespace in scope_stack if is_namespace and name)

    def close_scope(target: str | None) -> None:
        if not scope_stack:
            return
        if not target:
            scope_stack.pop()
            return
        normalized = normalize_identifier(target)
        if "." in normalized:
            segments = normalized.split(".")
            if [entry[0] for entry in scope_stack[-len(segments):]] == segments:
                del scope_stack[-len(segments):]
                return
            normalized = segments[0]
        for index in range(len(scope_stack) - 1, -1, -1):
            name, _ = scope_stack[index]
            if name == normalized:
                del scope_stack[index:]
                return
        scope_stack.pop()

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.kind == "ident" and tok.value == "namespace":
            name_idx = i + 1
            if name_idx < len(tokens) and tokens[name_idx].kind == "ident":
                raw_name = normalize_identifier(tokens[name_idx].value)
                for segment in raw_name.split("."):
                    scope_stack.append((segment, True))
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
            target = None
            if name_idx < len(tokens) and tokens[name_idx].kind == "ident":
                target = tokens[name_idx].value
            close_scope(target)
            i = name_idx + 1 if target is not None else i + 1
            continue
        if tok.kind == "ident" and tok.value in selected_kinds:
            name_idx = i + 1
            if name_idx >= len(tokens):
                break
            name_tok = tokens[name_idx]
            if name_tok.kind != "ident":
                i += 1
                continue
            sig_end, body_started = _declaration_end(tokens, name_idx)
            if not body_started:
                # A body-less declaration (an axiom or a bare opaque) is complete at
                # its signature. Scanning for a body from the next token would start
                # *on* the following declaration and swallow it, hiding a def or a
                # theorem from the kernel audit and from the signature snapshot.
                body_end = sig_end
            elif sig_end >= len(tokens) - 1:
                body_end = len(tokens) - 1
            else:
                body_end = _body_end(tokens, sig_end + 1)
            # The terminator (':=', '|', 'where', ...) marks the start of the body
            # and is therefore not part of the pinned signature.
            sig_tokens = tuple(
                normalize_identifier(t.value) if t.kind == "ident" else t.value
                for t in tokens[name_idx : sig_end if body_started else sig_end + 1]
            )
            last_tok = tokens[body_end]
            decls.append(
                Declaration(
                    kind=tok.value,
                    name=_qualified(
                        namespace_prefix().split(".") if namespace_prefix() else [],
                        normalize_identifier(name_tok.value),
                    ),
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


AUDITABLE_DECLARATION_KINDS = frozenset({"theorem", "lemma", "def", "abbrev", "instance", "axiom", "opaque"})


def audit_declarations(source: str) -> list[Declaration]:
    """Declarations the kernel axiom audit must cover.

    The audit used to be limited to `theorem`/`lemma`, which let a plain
    `def bad : False := by sorry` (with the sorry warning suppressed) pass an
    otherwise clean admission (red-team P1). Everything that can introduce an
    axiom dependency in the compiled module is audited instead.
    """
    return parse_declarations(source, kinds=AUDITABLE_DECLARATION_KINDS)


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


# ---------------------------------------------------------------------------
# Kernel-level type audit
# ---------------------------------------------------------------------------

_KERNEL_META_KEYS = frozenset({"pos", "source", "binderName", "hash", "origin"})


def _canonical_type_node(node):
    """Strip irrelevant metadata from a serialized elaborated type tree."""
    if isinstance(node, dict):
        return {
            key: _canonical_type_node(value)
            for key, value in sorted(node.items())
            if key not in _KERNEL_META_KEYS
        }
    if isinstance(node, list):
        return [_canonical_type_node(item) for item in node]
    return node


def canonical_type(node) -> dict:
    """Return the canonical, metadata-free representation of an elaborated type."""
    value = _canonical_type_node(node)
    return value if isinstance(value, dict) else {"value": value}


def kernel_type_digest(node) -> str:
    payload = json.dumps(canonical_type(node), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compare_kernel_types(base: dict | None, head: dict | None) -> bool:
    """Semantic comparison of two `ConstantInfo.type` serialisations.

    Binder names, source positions and metadata annotations are ignored; const
    names, universe levels, binder info and application structure are compared.
    Returns False when either side is missing, so callers fail closed.
    """
    if not base or not head:
        return False
    return kernel_type_digest(base) == kernel_type_digest(head)


def compare_declarations(base_type: dict | None, head_type: dict | None) -> bool:
    """Alias used by the admission kernel stage for elaborated type comparisons."""
    return compare_kernel_types(base_type, head_type)


def statement_digest(source: str) -> str:
    """sha256 over the sorted declaration fingerprints of a source file."""
    decls = parse_declarations(source)
    payload = "\n".join(f"{d.name}:{d.fingerprint}" for d in sorted(decls, key=lambda d: d.name))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
