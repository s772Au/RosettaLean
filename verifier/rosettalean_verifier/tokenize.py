"""A small, dependency-free Lean 4 lexer used for admission analysis.

The admission policy must never be fooled by constructs that *look* like forbidden
keywords but are not code:

* `-- sorry` is a line comment,
* `/-- we do not use sorry here -/` is a block comment,
* `"sorry"` and `r#"axiom"#` are string literals,
* `sorry_free` is a perfectly ordinary identifier.

A substring matcher gets all four wrong. This lexer therefore produces a token
stream with comments and string bodies separated out.

Two Lean-specific hazards are handled explicitly:

1. **Identifier obfuscation.** Lean lets any unicode identifier be quoted with
   French quotes (`«sorryAx»`) and any name be rooted with `_root_.`; both are
   normalisation layers that must be stripped *before* rule matching, otherwise
   `«sorryAx»` or `_root_.sorryAx` slip past the keyword rules.
2. **Interpolated strings.** `s!"{sorryAx ...}"`, `m!"..."` and `f!"..."` contain
   Lean expressions inside braces. Swallowing the whole interpolation as an opaque
   string literal would hide executable code from the scanner, so the expressions
   are tokenized recursively and emitted as ordinary tokens.
"""

from __future__ import annotations

from dataclasses import dataclass

IDENT_START = "_«"
IDENT_EXTRA = "_'«»"
SUBSCRIPTS = "₀₁₂₃₄₅₆₇₈₉"
WHITESPACE = " \t\r\n\f\v"


@dataclass(frozen=True)
class Token:
    """One lexical token of a Lean 4 source file."""

    kind: str  # ident | num | str | char | comment | sym | cmd | eof
    value: str
    line: int  # 1-based
    col: int  # 1-based, unicode codepoint offsets within the line
    start: int  # offset of the first character
    end: int  # offset one past the last character

    def is_code(self) -> bool:
        return self.kind not in ("comment", "eof")

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Token({self.kind!r}, {self.value!r}, {self.line}:{self.col})"


def _split_identifier_segments(value: str) -> list[str]:
    """Split a dotted Lean name, respecting French-quoted segments."""
    segments: list[str] = []
    buffer: list[str] = []
    in_quotes = False
    for ch in value:
        if ch == "«" and not in_quotes:
            in_quotes = True
            continue
        if ch == "»" and in_quotes:
            in_quotes = False
            continue
        if ch == "." and not in_quotes:
            if buffer:
                segments.append("".join(buffer))
                buffer = []
            continue
        buffer.append(ch)
    if buffer:
        segments.append("".join(buffer))
    return segments


def normalize_identifier(value: str) -> str:
    """Strip obfuscation layers from a Lean identifier.

    * `«sorryAx»` -> `sorryAx`
    * `_root_.sorryAx` -> `sorryAx`
    * `Nat.«sorryAx»` -> `Nat.sorryAx`
    * `_root_.IO.Process.spawn` -> `IO.Process.spawn`

    Non-identifier input is returned unchanged.
    """
    if not value:
        return value
    segments = _split_identifier_segments(value)
    if not segments:
        return value
    if segments[0] == "_root_":
        segments = segments[1:]
    if not segments:
        return value
    return ".".join(segments)


def _is_obfuscated(value: str) -> bool:
    return normalize_identifier(value) != value


def _is_ident_start(ch: str) -> bool:
    return ch == "_" or ch == "«" or ch.isalpha()


def _is_ident_rest(ch: str) -> bool:
    return ch.isalnum() or ch in IDENT_EXTRA or ch in SUBSCRIPTS


class _Scanner:
    def __init__(self, text: str, *, line_offset: int = 0, col_offset: int = 0, pos_offset: int = 0) -> None:
        self.text = text
        self.n = len(text)
        self.i = 0
        self.line = 1
        self.line_start = 0
        self.line_offset = line_offset
        self.col_offset = col_offset
        self.pos_offset = pos_offset

    # -- position handling -------------------------------------------------
    def emit(self, kind: str, value: str, start: int, start_line: int, start_col: int) -> Token:
        return Token(
            kind,
            value,
            start_line + self.line_offset,
            start_col,
            start + self.pos_offset,
            self.i + self.pos_offset,
        )

    def advance_newlines(self, from_idx: int, to_idx: int) -> None:
        segment = self.text[from_idx:to_idx]
        count = segment.count("\n")
        if count:
            self.line += count
            self.line_start = from_idx + segment.rfind("\n") + 1

    def col_of(self, idx: int) -> int:
        base = idx - self.line_start + 1
        if self.line == 1:
            return base + self.col_offset
        return base

    # -- literal recognition ----------------------------------------------
    def try_string(self) -> int | None:
        """Return the end offset of a string literal starting at self.i, else None.

        Recognises plain strings, raw strings with hash delimiters and (for
        non-interpolated cases) the interpolated s!/m!/f! forms.
        """
        t = self.text
        i = self.i
        prefix_hashes = 0
        j = i
        if t.startswith("r", i):
            j = i + 1
            while j < self.n and t[j] == "#":
                prefix_hashes += 1
                j += 1
            if j >= self.n or t[j] != '"':
                return None
            raw = True
        elif i + 1 < self.n and t[i] in "smf" and t[i + 1] == "!":
            j = i + 2
            if j >= self.n or t[j] != '"':
                return None
            raw = False
        elif i < self.n and t[i] == '"':
            j = i
            raw = False
        else:
            return None
        k = j + 1
        while k < self.n:
            ch = t[k]
            if ch == "\\" and not raw:
                k += 2
                continue
            if ch == '"':
                h = 0
                while k + 1 + h < self.n and t[k + 1 + h] == "#":
                    h += 1
                if h >= prefix_hashes:
                    return k + 1 + prefix_hashes
                k += 1
                continue
            k += 1
        return -1  # A literal began but never closed.

    def try_char(self) -> int | None:
        t = self.text
        i = self.i
        if i >= self.n or t[i] != "'":
            return None
        j = i + 1
        if j >= self.n or t[j] == "\n":
            return None
        if t[j] == "\\":
            j += 2
            while j < self.n and j < i + 12 and t[j] != "'":
                j += 1
            if j < self.n and t[j] == "'":
                return j + 1
            return None
        if j + 1 < self.n and t[j + 1] == "'":
            return j + 2
        return None

    def try_block_comment(self) -> int | None:
        t = self.text
        if not t.startswith("/-", self.i):
            return None
        depth = 0
        k = self.i
        while k < self.n:
            if t.startswith("/-", k):
                depth += 1
                k += 2
            elif t.startswith("-/", k):
                depth -= 1
                k += 2
                if depth == 0:
                    return k
            else:
                k += 1
        return self.n

    def try_line_comment(self) -> int | None:
        if not self.text.startswith("--", self.i):
            return None
        k = self.text.find("\n", self.i)
        return self.n if k < 0 else k


_BACKSLASH = chr(92)
_HASH = chr(35)
_QUOTE = chr(34)
_SINGLE_QUOTE = chr(39)
_NEWLINE = chr(10)

def _skip_string_literal(text: str, quote_index: int) -> int:
    """Return the index one past the closing quote of a plain string literal."""
    i = quote_index + 1
    n = len(text)
    while i < n:
        if text[i] == _BACKSLASH:
            i += 2
            continue
        if text[i] == _QUOTE:
            return i + 1
        i += 1
    return n


def _skip_raw_string(text: str, hash_start: int) -> int | None:
    """Skip a raw string literal whose delimiter starts at *hash_start*."""
    n = len(text)
    hashes = 0
    i = hash_start
    while i < n and text[i] == _HASH:
        hashes += 1
        i += 1
    if i >= n or text[i] != _QUOTE:
        return None
    terminator = _QUOTE + _HASH * hashes
    end = text.find(terminator, i + 1)
    return n if end < 0 else end + len(terminator)


def _skip_char_literal(text: str, quote_index: int) -> int | None:
    """Skip a Lean character literal, e.g. a single quoted character.

    Returns one past the closing quote, or None when this quote character is a
    prime/other token rather than a literal (identifiers such as x-prime).
    """
    n = len(text)
    i = quote_index + 1
    if i >= n or text[i] == _NEWLINE:
        return None
    if text[i] == _BACKSLASH:
        i += 2
        while i < n and text[i] != _SINGLE_QUOTE and text[i] != _NEWLINE:
            i += 1
        return i + 1 if i < n and text[i] == _SINGLE_QUOTE else None
    if i + 1 < n and text[i + 1] == _SINGLE_QUOTE:
        return i + 2
    return None


def _skip_block_comment(text: str, start: int) -> int:
    n = len(text)
    depth = 0
    i = start
    while i < n:
        if text.startswith("/-", i):
            depth += 1
            i += 2
        elif text.startswith("-/", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    return n


def _find_interpolation_end_for_string(text: str, quote_index: int) -> int | None:
    """Skip a complete interpolated string starting at its opening quote.

    Returns one past the closing quote, or None when the string never closes.
    """
    i = quote_index + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == _BACKSLASH:
            i += 2
            continue
        if ch == _QUOTE:
            return i + 1
        if ch == "{":
            end = _find_interpolation_end(text, i + 1)
            if end is None:
                return None
            i = end + 1
            continue
        i += 1
    return None


def _find_interpolation_end(text: str, start: int) -> int | None:
    """Given *start* at the first char after an interpolation brace, return the
    index of the matching closing brace, or None when it is unterminated.

    The scan has to understand Lean lexical structure: a character literal whose
    content is a quote, or a comment containing a quote, inside an interpolation
    must not be mistaken for the start of a nested string. Otherwise the rest of
    the file is swallowed and the admission scanners go blind (red-team P0).
    """
    depth = 1
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if text.startswith("--", i):
            newline = text.find(_NEWLINE, i)
            i = n if newline < 0 else newline + 1
            continue
        if text.startswith("/-", i):
            i = _skip_block_comment(text, i)
            continue
        if ch == "r" and i + 1 < n and (text[i + 1] == _HASH or text[i + 1] == _QUOTE):
            end = _skip_raw_string(text, i + 1)
            if end is not None:
                i = end
                continue
        if ch in "smf" and i + 2 < n and text[i + 1] == "!" and text[i + 2] == _QUOTE:
            end = _find_interpolation_end_for_string(text, i + 2)
            if end is None:
                return None
            i = end
            continue
        if ch == _QUOTE:
            i = _skip_string_literal(text, i)
            continue
        if ch == _SINGLE_QUOTE:
            end = _skip_char_literal(text, i)
            if end is not None:
                i = end
                continue
            i += 1
            continue
        if ch == "{":
            depth += 1
            i += 1
            continue
        if ch == "}":
            depth -= 1
            if depth == 0:
                return i
            i += 1
            continue
        i += 1
    return None



def _tokenize_interpolated(sc: _Scanner, prefix_end: int) -> list[Token]:
    """Tokenize an interpolated string starting at the opening quote.

    Emits one opaque string token per literal chunk (the first one carries the
    s!/m!/f! prefix) and recursively tokenizes every {expression} in between.
    """
    tokens: list[Token] = []
    t = sc.text
    quote_index = prefix_end  # index of the opening quote
    start = sc.i
    start_line, start_col = sc.line, sc.col_of(sc.i)
    chunk_start = start
    i = quote_index + 1
    while i < sc.n:
        ch = t[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            # closing quote: emit the tail chunk including the quote
            chunk = t[chunk_start : i + 1]
            if chunk:
                tokens.append(Token("str", chunk, start_line, start_col, chunk_start + sc.pos_offset, i + 1 + sc.pos_offset))
            sc.i = i + 1
            sc.advance_newlines(chunk_start, i + 1)
            return tokens
        if ch == "{":
            inner_start = i + 1
            end = _find_interpolation_end(t, inner_start)
            if end is None:
                # Fail closed. An unterminated interpolation means the scanner
                # cannot tell code from string content, so the remainder must be
                # reported instead of being silently swallowed as a literal:
                # red-team P0 showed a swallowed tail hiding an arbitrary axiom.
                chunk = t[chunk_start : sc.n]
                tokens.append(
                    Token(
                        "invalid",
                        chunk,
                        start_line,
                        start_col,
                        chunk_start + sc.pos_offset,
                        sc.n + sc.pos_offset,
                    )
                )
                sc.i = sc.n
                sc.advance_newlines(chunk_start, sc.n)
                return tokens
            chunk = t[chunk_start:i]
            if chunk:
                tokens.append(Token("str", chunk, start_line, start_col, chunk_start + sc.pos_offset, i + sc.pos_offset))
            inner_line = sc.line + t[chunk_start:i].count("\n")
            inner_col = sc.col_of(chunk_start) + (i - chunk_start) + 1 if t[chunk_start:i].count("\n") == 0 else 1
            inner = t[inner_start:end]
            inner_tokens = tokenize(
                inner,
                line_offset=(inner_line - 1),
                col_offset=(inner_col - 1),
                pos_offset=(inner_start + sc.pos_offset),
            )
            tokens.extend(token for token in inner_tokens if token.kind != "eof")
            # advance scanner state across the expression
            sc.advance_newlines(chunk_start, end + 1)
            sc.i = end + 1
            start_line, start_col = sc.line, sc.col_of(sc.i)
            chunk_start = sc.i
            i = sc.i
            continue
        if ch == "\n":
            pass
        i += 1
    # The literal may end immediately after a closed interpolation expression.
    chunk = t[chunk_start : sc.n]
    tokens.append(Token("invalid", chunk, start_line, start_col, chunk_start + sc.pos_offset, sc.n + sc.pos_offset))
    sc.i = sc.n
    sc.advance_newlines(chunk_start, sc.n)
    return tokens


def tokenize(
    text: str,
    *,
    include_comments: bool = True,
    line_offset: int = 0,
    col_offset: int = 0,
    pos_offset: int = 0,
) -> list[Token]:
    """Tokenize Lean 4 source text.

    Comments are emitted when *include_comments* is true; rule engines filter
    them out anyway. `line_offset`/`col_offset`/`pos_offset` support recursive
    tokenization of interpolated expression fragments.
    """
    sc = _Scanner(text, line_offset=line_offset, col_offset=col_offset, pos_offset=pos_offset)
    tokens: list[Token] = []
    text_len = sc.n
    while sc.i < text_len:
        i = sc.i
        ch = text[i]
        start_line, start_col = sc.line, sc.col_of(i)

        if ch in WHITESPACE:
            j = i + 1
            while j < text_len and text[j] in WHITESPACE:
                j += 1
            sc.advance_newlines(i, j)
            sc.i = j
            continue

        if text.startswith("/-", i):
            end = sc.try_block_comment()
            assert end is not None
            raw = text[i:end]
            tok = sc.emit("comment", raw, i, start_line, start_col)
            sc.i = end
            sc.advance_newlines(i, end)
            if include_comments:
                tokens.append(tok)
            continue

        if text.startswith("--", i):
            end = sc.try_line_comment()
            assert end is not None
            raw = text[i:end]
            tok = sc.emit("comment", raw, i, start_line, start_col)
            sc.i = end
            if include_comments:
                tokens.append(tok)
            continue

        # interpolated strings: s!"..." / m!"..." / f!"..."
        if i + 2 < text_len and text[i] in "smf" and text[i + 1] == "!" and text[i + 2] == '"':
            tokens.extend(_tokenize_interpolated(sc, i + 2))
            continue

        s_end = sc.try_string()
        if s_end is not None:
            invalid = s_end < 0
            if invalid:
                s_end = text_len
            raw = text[i:s_end]
            tok = sc.emit("invalid" if invalid else "str", raw, i, start_line, start_col)
            sc.i = s_end
            sc.advance_newlines(i, s_end)
            tokens.append(tok)
            continue

        if ch == "'":
            c_end = sc.try_char()
            if c_end is not None:
                raw = text[i:c_end]
                tok = sc.emit("char", raw, i, start_line, start_col)
                sc.i = c_end
                tokens.append(tok)
                continue
            sc.i = i + 1
            tokens.append(sc.emit("sym", "'", i, start_line, start_col))
            continue

        if ch == "#" and i + 1 < text_len and _is_ident_start(text[i + 1]):
            j = i + 1
            while j < text_len and (text[j].isalnum() or text[j] in "_'"):
                j += 1
            if j < text_len and text[j] == "!":
                j += 1
            raw = text[i:j]
            tokens.append(sc.emit("cmd", raw, i, start_line, start_col))
            sc.i = j
            continue

        if ch.isdigit():
            j = i
            if text.startswith("0x", i) or text.startswith("0X", i) or text.startswith("0b", i) \
                    or text.startswith("0o", i):
                j = i + 2
                while j < text_len and (text[j].isalnum() or text[j] == "_"):
                    j += 1
            else:
                while j < text_len and (text[j].isdigit() or text[j] == "_"):
                    j += 1
                if j + 1 < text_len and text[j] == "." and text[j + 1].isdigit():
                    j += 1
                    while j < text_len and (text[j].isdigit() or text[j] == "_"):
                        j += 1
                if j < text_len and text[j] in "eE":
                    k = j + 1
                    if k < text_len and text[k] in "+-":
                        k += 1
                    if k < text_len and text[k].isdigit():
                        j = k
                        while j < text_len and text[j].isdigit():
                            j += 1
            tokens.append(sc.emit("num", text[i:j], i, start_line, start_col))
            sc.i = j
            continue

        if _is_ident_start(ch):
            j = i
            if ch == "«":
                close = text.find("»", i + 1)
                j = text_len if close < 0 else close + 1
            else:
                j = i + 1
                while j < text_len:
                    if _is_ident_rest(text[j]):
                        j += 1
                        continue
                    if text[j] == "." and j + 1 < text_len and _is_ident_start(text[j + 1]):
                        j += 2
                        continue
                    break
            tokens.append(sc.emit("ident", text[i:j], i, start_line, start_col))
            sc.i = j
            continue

        two = text[i:i + 2]
        if two in (":=", "=>", "->", "<-", "..", "::"):
            tokens.append(sc.emit("sym", two, i, start_line, start_col))
            sc.i = i + 2
            continue

        tokens.append(sc.emit("sym", ch, i, start_line, start_col))
        sc.i = i + 1

    tokens.append(sc.emit("eof", "", sc.i, sc.line, sc.col_of(sc.i)))
    return tokens


def code_tokens(tokens: list[Token]) -> list[Token]:
    """Drop comment and EOF tokens, keeping string/char literals as opaque tokens."""
    return [token for token in tokens if token.kind not in ("comment", "eof")]


def token_stream_text(tokens: list[Token]) -> str:
    """Render tokens with a single space between them (used for signature comparison)."""
    return " ".join(token.value for token in tokens)


def strip_comments(text: str) -> str:
    """Return the source with comments replaced by equivalent newlines."""
    out: list[str] = []
    last = 0
    for token in tokenize(text, include_comments=True):
        if token.kind != "comment":
            continue
        out.append(text[last:token.start])
        out.append("\n" * text[token.start:token.end].count("\n"))
        last = token.end
    out.append(text[last:])
    return "".join(out)
