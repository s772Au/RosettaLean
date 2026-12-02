"""A small, dependency-free Lean 4 lexer used for admission analysis.

The admission policy must never be fooled by constructs that *look* like forbidden
keywords but are not code:

* `-- sorry` is a line comment,
* `/-- we do not use sorry here -/` is a block comment,
* `"sorry"` and `r#"axiom"#` are string literals,
* `sorry_free` is a perfectly ordinary identifier.

A substring matcher gets all four wrong. This lexer therefore produces a token
stream with comments and string bodies separated out, so every rule in
`rules.py` can match on *code tokens only* while still preserving line/column
information for review comments.
"""

from __future__ import annotations

from dataclasses import dataclass

IDENT_START = "_«\\"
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
    start: int  # byte-ish offset (python string offset) of the first character
    end: int  # offset one past the last character

    def is_code(self) -> bool:
        return self.kind not in ("comment", "eof")

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Token({self.kind!r}, {self.value!r}, {self.line}:{self.col})"


def _is_ident_start(ch: str) -> bool:
    return ch == "_" or ch == "«" or ch.isalpha()


def _is_ident_rest(ch: str) -> bool:
    return ch.isalnum() or ch in IDENT_EXTRA or ch in SUBSCRIPTS


class _Scanner:
    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)
        self.i = 0
        self.line = 1
        self.line_start = 0

    # -- position handling -------------------------------------------------
    def emit(self, kind: str, value: str, start: int, start_line: int, start_col: int) -> Token:
        return Token(kind, value, start_line, start_col, start, self.i)

    def advance_newlines(self, from_idx: int, to_idx: int) -> None:
        segment = self.text[from_idx:to_idx]
        count = segment.count("\n")
        if count:
            self.line += count
            self.line_start = from_idx + segment.rfind("\n") + 1

    def col_of(self, idx: int) -> int:
        return idx - self.line_start + 1

    # -- literal recognition ----------------------------------------------
    def try_string(self) -> int | None:
        """Return the end offset of a string literal starting at self.i, else None.

        Recognises plain strings, raw strings with `#` delimiters and the
        interpolated `s!"..."` / `m!"..."` / `f!"..."` forms.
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
        # j points at the opening quote
        k = j + 1
        while k < self.n:
            ch = t[k]
            if ch == "\\" and not raw:
                k += 2
                continue
            if ch == '"':
                # count closing hashes
                h = 0
                while k + 1 + h < self.n and t[k + 1 + h] == "#":
                    h += 1
                if h == prefix_hashes:
                    return k + 1 + h
                k += 1
                continue
            k += 1
        # Unterminated string: consume to EOF so downstream rules cannot be
        # smuggled into a fake "string" that the lexer would gobble forever.
        return self.n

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
            # optional `x` hex escapes are short; just look for the closing quote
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


def tokenize(text: str, *, include_comments: bool = True) -> list[Token]:
    """Tokenize Lean 4 source text.

    Comments are emitted as tokens of kind `comment` when *include_comments* is
    true (needed for line numbers and for tools that want to see them); every
    rule engine filters them out anyway.
    """
    sc = _Scanner(text)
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

        # block / line comments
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

        # string and character literals
        s_end = sc.try_string()
        if s_end is not None:
            raw = text[i:s_end]
            tok = sc.emit("str", raw, i, start_line, start_col)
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
            # lone quote: emit as symbol and move on
            sc.i = i + 1
            tokens.append(Token("sym", "'", start_line, start_col, i, sc.i))
            continue

        # command tokens: '#' immediately followed by an identifier
        if ch == "#" and i + 1 < text_len and _is_ident_start(text[i + 1]):
            j = i + 1
            while j < text_len and (text[j].isalnum() or text[j] in "_'"):
                j += 1
            # absorb trailing '!' of #eval! style commands
            if j < text_len and text[j] == "!":
                j += 1
            raw = text[i:j]
            tokens.append(Token("cmd", raw, start_line, start_col, i, j))
            sc.i = j
            continue

        # numeric literals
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
                # scientific / decimal exponent suffix
                if j < text_len and text[j] in "eE":
                    k = j + 1
                    if k < text_len and text[k] in "+-":
                        k += 1
                    if k < text_len and text[k].isdigit():
                        j = k
                        while j < text_len and text[j].isdigit():
                            j += 1
            tokens.append(Token("num", text[i:j], start_line, start_col, i, j))
            sc.i = j
            continue

        # identifiers (including dotted qualified names)
        if _is_ident_start(ch):
            j = i
            # '«' quoted identifiers swallow until '»'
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
                        # avoid swallowing '..' range notation
                        j += 2
                        continue
                    break
            tokens.append(Token("ident", text[i:j], start_line, start_col, i, j))
            sc.i = j
            continue

        # multi-character symbols worth keeping atomic
        two = text[i:i + 2]
        if two in (":=", "=>", "->", "<-", "..", "::"):
            tokens.append(Token("sym", two, start_line, start_col, i, i + 2))
            sc.i = i + 2
            continue

        tokens.append(Token("sym", ch, start_line, start_col, i, i + 1))
        sc.i = i + 1

    tokens.append(Token("eof", "", sc.line, sc.col_of(sc.i), text_len, text_len))
    return tokens


def code_tokens(tokens: list[Token]) -> list[Token]:
    """Drop comment and EOF tokens, keeping string/char literals as opaque tokens."""
    return [t for t in tokens if t.kind not in ("comment", "eof")]


def token_stream_text(tokens: list[Token]) -> str:
    """Render tokens with a single space between them (used for signature comparison)."""
    return " ".join(t.value for t in tokens)


def strip_comments(text: str) -> str:
    """Return the source with comments replaced by equivalent newlines.

    Line numbering is preserved so diagnostics derived from the stripped text
    still point at the original lines.
    """
    out: list[str] = []
    last = 0
    for tok in tokenize(text, include_comments=True):
        if tok.kind != "comment":
            continue
        out.append(text[last:tok.start])
        out.append("\n" * text[tok.start:tok.end].count("\n"))
        last = tok.end
    out.append(text[last:])
    return "".join(out)
