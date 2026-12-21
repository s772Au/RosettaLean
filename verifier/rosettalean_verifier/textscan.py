"""An independent second opinion about what a Lean source file contains.

The admission rules are evaluated on the token stream produced by
:mod:`rosettalean_verifier.tokenize`. A lexer bug there can make arbitrary code
invisible to every downstream stage at once (red-team P0: an unterminated
interpolation swallowed the rest of the file, hiding an `axiom`).

This module therefore implements the same "strip comments and literals, then look
for hazardous words" analysis with a *separate* hand-written state machine and no
shared code. The preflight stage compares the two analyses and rejects the file
when they disagree, so a future lexer regression fails closed instead of silently
blinding the scanner.
"""

from __future__ import annotations

from dataclasses import dataclass

# Characters spelled out so this module stays readable without escape soup.
_BACKSLASH = chr(92)
_QUOTE = chr(34)
_SINGLE = chr(39)
_NEWLINE = chr(10)
_HASH = chr(35)

# Hazard words that must never appear as code in a theorem module. The mapping
# is word -> tokenizer rule id it would produce, so a disagreement report can
# name the rule the tokenizer failed to fire.
HAZARDOUS_WORDS: dict[str, str] = {
    "axiom": "axiom",
    "opaque": "opaque",
    "unsafe": "unsafe",
    "partial": "partial",
    "native_decide": "native_decide",
    "admit": "admit",
    "sorry": "sorry",
    "sorryAx": "sorryAx",
    "implemented_by": "implemented_by",
    "extern": "extern",
    "elab": "custom_elaborator",
    "macro": "custom_macro",
    "syntax": "custom_syntax",
    "initialize": "initialize",
    "builtin_initialize": "builtin_initialize",
    "notation": "notation_injection",
    "attribute": "attribute_command",
    "include": "include_injection",
    "variable": "variable_injection",
}


@dataclass(frozen=True)
class WordHit:
    """One hazardous word found by the independent scanner."""

    word: str
    rule: str
    line: int


def _mask_comments_and_literals(source: str) -> str:
    """Return *source* with comments and literals blanked out (newlines kept).

    Implemented as an explicit state machine over the raw text. Interpolated
    strings are the only place where literal content becomes code again, so the
    braced expressions inside s!/m!/f! strings are kept (and scanned) as code.
    """
    out: list[str] = []
    n = len(source)
    i = 0

    def emit(ch: str) -> None:
        out.append(ch)

    def blank(count: int) -> None:
        for _ in range(count):
            out.append(" ")

    while i < n:
        ch = source[i]
        if source.startswith("--", i):
            end = source.find(_NEWLINE, i)
            end = n if end < 0 else end
            blank(end - i)
            i = end
            continue
        if source.startswith("/-", i):
            i = _mask_block_comment(source, i, out, blank)
            continue
        if ch == "r" and i + 1 < n and (source[i + 1] == _HASH or source[i + 1] == _QUOTE):
            end = _raw_string_end(source, i + 1)
            if end is not None:
                blank(end - i)
                i = end
                continue
        if ch in "smf" and i + 2 < n and source[i + 1] == "!" and source[i + 2] == _QUOTE:
            i = _mask_interpolated(source, i + 2, out, blank, emit)
            continue
        if ch == _QUOTE:
            end = _string_end(source, i)
            blank(end - i)
            i = end
            continue
        if ch == _SINGLE:
            end = _char_end(source, i)
            if end is not None:
                blank(end - i)
                i = end
                continue
        emit(ch)
        i += 1
    return "".join(out)


def _mask_block_comment(source: str, start: int, out: list[str], blank) -> int:
    n = len(source)
    depth = 0
    i = start
    while i < n:
        if source.startswith("/-", i):
            depth += 1
            blank(2)
            i += 2
        elif source.startswith("-/", i):
            depth -= 1
            blank(2)
            i += 2
            if depth == 0:
                return i
        else:
            if source[i] == _NEWLINE:
                out.append(_NEWLINE)
            else:
                blank(1)
            i += 1
    return n


def _string_end(source: str, quote_index: int) -> int:
    n = len(source)
    i = quote_index + 1
    while i < n:
        if source[i] == _BACKSLASH:
            i += 2
            continue
        if source[i] == _QUOTE:
            return i + 1
        i += 1
    return n


def _raw_string_end(source: str, hash_index: int) -> int | None:
    n = len(source)
    hashes = 0
    i = hash_index
    while i < n and source[i] == _HASH:
        hashes += 1
        i += 1
    if i >= n or source[i] != _QUOTE:
        return None
    terminator = _QUOTE + _HASH * hashes
    found = source.find(terminator, i + 1)
    return n if found < 0 else found + len(terminator)


def _char_end(source: str, quote_index: int) -> int | None:
    n = len(source)
    i = quote_index + 1
    if i >= n or source[i] == _NEWLINE:
        return None
    if source[i] == _BACKSLASH:
        i += 2
        while i < n and source[i] != _SINGLE and source[i] != _NEWLINE:
            i += 1
        return i + 1 if i < n and source[i] == _SINGLE else None
    if i + 1 < n and source[i + 1] == _SINGLE:
        return i + 2
    return None


def _mask_interpolated(source: str, quote_index: int, out: list[str], blank, emit) -> int:
    """Mask the literal chunks of an interpolated string but keep its code.

    The braced expressions are appended verbatim so the word scan still sees any
    hazardous identifier used as an interpolation argument.
    """
    n = len(source)
    i = quote_index + 1
    while i < n:
        ch = source[i]
        if ch == _BACKSLASH:
            blank(2)
            i += 2
            continue
        if ch == _QUOTE:
            blank(1)
            return i + 1
        if ch == "{":
            end = _matching_brace(source, i + 1)
            if end is None:
                blank(n - i)
                return n
            emit(" ")
            out.append(source[i + 1 : end])
            emit(" ")
            i = end + 1
            continue
        if ch == _NEWLINE:
            out.append(_NEWLINE)
        else:
            blank(1)
        i += 1
    return n


def _matching_brace(source: str, start: int) -> int | None:
    """Index of the brace matching an already-consumed opening brace."""
    depth = 1
    i = start
    n = len(source)
    while i < n:
        ch = source[i]
        if source.startswith("--", i):
            found = source.find(_NEWLINE, i)
            i = n if found < 0 else found + 1
            continue
        if source.startswith("/-", i):
            i = _skip_block(source, i)
            continue
        if ch == _QUOTE:
            i = _string_end(source, i)
            continue
        if ch == _SINGLE:
            end = _char_end(source, i)
            i = end if end is not None else i + 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _skip_block(source: str, start: int) -> int:
    n = len(source)
    depth = 0
    i = start
    while i < n:
        if source.startswith("/-", i):
            depth += 1
            i += 2
        elif source.startswith("-/", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    return n


def _identifier_words(masked: str) -> list[tuple[str, int]]:
    """Split masked source into (word, line) pairs.

    Dots and primes separate word parts; French-quoted identifiers are kept as a
    single word so that a harmless name such as the one inside guillemets does not
    look like the bare keyword.
    """
    words: list[tuple[str, int]] = []
    line = 1
    current: list[str] = []
    start_line = line
    in_guillemets = False
    for ch in masked:
        if ch == "«":
            in_guillemets = True
            if not current:
                start_line = line
            current.append(ch)
            continue
        if ch == "»":
            in_guillemets = False
            current.append(ch)
            continue
        if in_guillemets:
            if ch == _NEWLINE:
                line += 1
            current.append(ch)
            continue
        if ch == _NEWLINE:
            if current:
                words.append(("".join(current), start_line))
                current = []
            line += 1
            continue
        if ch.isalnum() or ch == "_":
            if not current:
                start_line = line
            current.append(ch)
            continue
        if current:
            words.append(("".join(current), start_line))
            current = []
    if current:
        words.append(("".join(current), start_line))
    return words


def hazard_hits(source: str, *, disabled_rules: frozenset[str] | set[str] = frozenset()) -> list[WordHit]:
    """Hazardous words present in *source* according to the independent scanner."""
    masked = _mask_comments_and_literals(source)
    hits: list[WordHit] = []
    for word, line in _identifier_words(masked):
        rule = HAZARDOUS_WORDS.get(word)
        if rule is None or rule in disabled_rules:
            continue
        hits.append(WordHit(word=word, rule=rule, line=line))
    return hits


def masked_code(source: str) -> str:
    """Expose the masked text for tests and diagnostics."""
    return _mask_comments_and_literals(source)


__all__ = ["HAZARDOUS_WORDS", "WordHit", "hazard_hits", "masked_code"]