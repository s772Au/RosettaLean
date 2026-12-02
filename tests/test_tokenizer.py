"""Lexer behaviour that the admission policy depends on."""

from __future__ import annotations

from rosettalean_verifier.tokenize import code_tokens, strip_comments, tokenize


def test_line_comment_does_not_leak_into_code() -> None:
    tokens = tokenize("theorem foo : True := by -- sorry\n  trivial\n")
    assert any(token.kind == "comment" for token in tokens)
    assert [token.value for token in code_tokens(tokens) if token.value == "sorry"] == []


def test_nested_block_comment_is_one_token() -> None:
    source = "/- outer /- inner -/ still comment -/ theorem foo : True := trivial"
    tokens = tokenize(source)
    comment = tokens[0]
    assert comment.kind == "comment"
    assert comment.value.startswith("/- outer")
    assert comment.value.endswith("comment -/")
    assert code_tokens(tokens)[0].value == "theorem"


def test_string_literals_with_forbidden_words_are_opaque() -> None:
    tokens = tokenize('def s : String := "sorry axiom #eval IO.Process.spawn"\n')
    literal = [token for token in tokens if token.kind == "str"]
    assert len(literal) == 1
    assert "sorry" in literal[0].value


def test_raw_and_interpolated_strings() -> None:
    source = 'def a := r#"raw "quoted" text"#\ndef b := s!"value {1 + 1}"\n'
    tokens = tokenize(source)
    strings = [token for token in tokens if token.kind == "str"]
    assert len(strings) == 2
    assert strings[0].value == 'r#"raw "quoted" text"#'
    assert strings[1].value.startswith('s!"')


def test_dotted_qualified_names_are_single_identifiers() -> None:
    tokens = tokenize("example : IO.Process.spawn := x\n")
    values = [token.value for token in code_tokens(tokens)]
    assert "IO.Process.spawn" in values


def test_char_literals_and_primes_are_distinguished() -> None:
    source = "def c : Char := 'a'\ntheorem h' : True := trivial\n"
    tokens = tokenize(source)
    chars = [token for token in tokens if token.kind == "char"]
    assert len(chars) == 1
    identifiers = [token.value for token in tokens if token.kind == "ident"]
    assert "h'" in identifiers


def test_unicode_identifiers_and_subscripts() -> None:
    tokens = tokenize("theorem ε_prop (n₁ : Nat) : True := trivial\n")
    identifiers = [token.value for token in tokens if token.kind == "ident"]
    assert "ε_prop" in identifiers
    assert "n₁" in identifiers


def test_command_tokens_are_atomic() -> None:
    tokens = tokenize("#eval 1 + 1\n#check Nat\n")
    commands = [token.value for token in tokens if token.kind == "cmd"]
    assert commands == ["#eval", "#check"]


def test_strip_comments_preserves_line_numbers() -> None:
    source = "theorem a : True := trivial\n/- multi\nline -/\ntheorem b : True := trivial\n"
    stripped = strip_comments(source)
    assert stripped.count("\n") == source.count("\n")
    assert stripped.splitlines()[3].startswith("theorem b")


def test_unterminated_string_does_not_break_lexer() -> None:
    tokens = tokenize('def s := "unterminated sorry')
    assert tokens[-1].kind == "eof"
    assert any(token.kind == "str" for token in tokens)
