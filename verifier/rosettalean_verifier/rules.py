"""Admission rules evaluated on the Lean token stream.

Each rule has a stable id (used in review comments and CI logs), a category, one
or more match patterns, and a human remediation hint. Rules are *data*: the
default set can be extended by a downstream repository through the
`[verifier]` section of `rosettalean.toml` without patching code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Literal

from .tokenize import Token, normalize_identifier

Severity = Literal["error", "warning"]


@dataclass(frozen=True)
class Rule:
    """A single admission rule."""

    id: str
    category: str
    message: str
    remediation: str
    matcher: str  # ident_exact | ident_prefix | cmd_exact | decl_keyword
    patterns: tuple[str, ...]
    severity: Severity = "error"

    def matches(self, token: Token) -> bool:
        if token.kind not in ("ident", "cmd"):
            return False
        value = token.value
        # Lean obfuscation layers are stripped before matching: «sorryAx»,
        # _root_.sorryAx and Nat.«sorryAx» must all be seen as sorryAx.
        normalized = normalize_identifier(value)
        obfuscated = normalized != value
        if self.matcher == "ident_exact":
            if token.kind != "ident":
                return False
            if any(normalized == p for p in self.patterns):
                return True
            # Only obfuscated spellings get suffix matching, so an ordinary
            # field projection such as x.sorry is not mistaken for a keyword.
            if obfuscated:
                return any(normalized.split(".")[-1] == p for p in self.patterns)
            return False
        if self.matcher == "ident_prefix":
            for p in self.patterns:
                if normalized == p or normalized.startswith(p + "."):
                    return True
            return False
        if self.matcher == "cmd_exact":
            return token.kind == "cmd" and any(value == p for p in self.patterns)
        if self.matcher == "decl_keyword":
            return token.kind == "ident" and any(normalized == p for p in self.patterns)
        raise ValueError(f"unknown matcher {self.matcher!r}")


def _reliability_rules() -> tuple[Rule, ...]:
    return (
        Rule(
            id="sorry",
            category="reliability",
            message="placeholder proof 'sorry' found; the module is not proved",
            remediation="Replace the placeholder with a complete proof term or tactic script.",
            matcher="ident_exact",
            patterns=("sorry",),
        ),
        Rule(
            id="sorryAx",
            category="reliability",
            message="unsound axiom 'sorryAx' referenced directly",
            remediation="Remove the reference; the goal must be closed by the kernel.",
            matcher="ident_exact",
            patterns=("sorryAx",),
        ),
        Rule(
            id="axiom",
            category="reliability",
            message="new global assumption declared with 'axiom'",
            remediation="Prove the statement instead, or move the assumption into an explicit hypothesis.",
            matcher="decl_keyword",
            patterns=("axiom",),
        ),
        Rule(
            id="opaque",
            category="reliability",
            message="'opaque' hides a definition body from kernel reduction",
            remediation="Use a transparent 'def' so downstream proofs reduce as expected.",
            matcher="decl_keyword",
            patterns=("opaque",),
        ),
        Rule(
            id="unsafe",
            category="reliability",
            message="'unsafe' declaration leaves Lean's safe fragment",
            remediation="Keep the proof inside the safe fragment.",
            matcher="decl_keyword",
            patterns=("unsafe",),
        ),
        Rule(
            id="partial",
            category="reliability",
            message="'partial' definition admits non-termination, breaking consistency",
            remediation="Use a structurally recursive / well-founded definition.",
            matcher="decl_keyword",
            patterns=("partial",),
        ),
        Rule(
            id="implemented_by",
            category="reliability",
            message="'implemented_by' replaces the kernel-visible body with opaque code",
            remediation="Remove the attribute; the kernel must see the real body.",
            matcher="ident_exact",
            patterns=("implemented_by",),
        ),
        Rule(
            id="extern",
            category="reliability",
            message="'@[extern]' binds a declaration to host-language code",
            remediation="Remove the external binding; proofs must be pure Lean.",
            matcher="ident_exact",
            patterns=("extern",),
        ),
        Rule(
            id="native_decide",
            category="reliability",
            message="'native_decide' trusts an unverified native oracle",
            remediation="Use 'decide' or provide an explicit proof of the Decidable instance.",
            matcher="ident_exact",
            patterns=("native_decide",),
        ),
        Rule(
            id="unsafeCast",
            category="reliability",
            message="'unsafeCast' bypasses type checking",
            remediation="Express the coercion with a proved equality or a typed instance.",
            matcher="ident_exact",
            patterns=("unsafeCast",),
        ),
        Rule(
            id="admit",
            category="reliability",
            message="placeholder term 'admit' found; the goal is not proved",
            remediation="Replace the placeholder with a complete proof.",
            matcher="ident_exact",
            patterns=("admit",),
        ),
        Rule(
            id="builtin_initialize",
            category="code_execution",
            message="'builtin_initialize' registers compile-time code in the builtin environment",
            remediation="Builtin initializers belong to tooling, never to the theorems tree.",
            matcher="decl_keyword",
            patterns=("builtin_initialize",),
        ),
        Rule(
            id="dbg_trace",
            category="code_execution",
            message="'dbg_trace' evaluates debug terms during elaboration",
            remediation="Remove debug tracing from theorem files.",
            matcher="ident_exact",
            patterns=("dbg_trace",),
        ),
        Rule(
            id="resource_bomb_option",
            category="code_execution",
            message="compiler resource-limit options can hang or exhaust the verifier",
            remediation="Do not set maxRecDepth/maxHeartbeats/maxSynthDepth in theorem files.",
            matcher="ident_exact",
            patterns=("maxRecDepth", "maxHeartbeats", "maxSynthDepth"),
        ),
    )


def _code_execution_rules() -> tuple[Rule, ...]:
    return (
        Rule(
            id="command_eval",
            category="code_execution",
            message="'#eval' executes code while elaborating the file",
            remediation="Move experiments to a scratch file outside the theorems tree.",
            matcher="cmd_exact",
            patterns=("#eval", "#eval!", "#eval+", "#run_cmd", "#run_elab", "#run_tac"),
        ),
        Rule(
            id="io_namespace",
            category="code_execution",
            message="'IO.' brings arbitrary side effects into a proof file",
            remediation="Proofs are pure; IO belongs in tooling, not in the theorems tree.",
            matcher="ident_prefix",
            patterns=("IO",),
        ),
        Rule(
            id="system_namespace",
            category="code_execution",
            message="'System.' exposes process, filesystem and environment access",
            remediation="Remove system access; the sandbox denies it and the patch is rejected.",
            matcher="ident_prefix",
            patterns=("System",),
        ),
        Rule(
            id="custom_elaborator",
            category="code_execution",
            message="custom 'elab'/'elab_rules' declaration executes arbitrary compile-time code",
            remediation="Elaborators are tooling, not mathematics; keep them out of the corpus.",
            matcher="decl_keyword",
            patterns=("elab", "elab_rules"),
        ),
        Rule(
            id="custom_macro",
            category="code_execution",
            message="custom 'macro'/'macro_rules' declaration executes arbitrary compile-time code",
            remediation="Remove the macro; use ordinary notation or a lemma instead.",
            matcher="decl_keyword",
            patterns=("macro", "macro_rules"),
        ),
        Rule(
            id="custom_syntax",
            category="code_execution",
            message="custom 'syntax' declaration adds a parser surface feeding macros/elaborators",
            remediation="Remove the syntax declaration from the corpus.",
            matcher="decl_keyword",
            patterns=("syntax", "declare_syntax_cat"),
        ),
        Rule(
            id="initialize",
            category="code_execution",
            message="'initialize' runs code when the module is loaded",
            remediation="Initializers belong to tooling and are rejected in the theorems tree.",
            matcher="decl_keyword",
            patterns=("initialize", "initialize_simps_projections"),
        ),
    )


def _declaration_injection_rules() -> tuple[Rule, ...]:
    """Constructs that can shadow or rewrite the meaning of base syntax/types.

    A theorem module must not define notation, parsers or variables that change
    how existing names elaborate: attribution and statement pinning assume the
    file is a plain sequence of declarations.
    """
    return (
        Rule(
            id="notation_injection",
            category="declaration_hazard",
            message="custom notation can shadow base names and change elaboration",
            remediation="Remove notation declarations from the theorem corpus.",
            matcher="decl_keyword",
            patterns=("notation", "infix", "infixl", "infixr", "prefix", "postfix"),
        ),
        Rule(
            id="include_injection",
            category="declaration_hazard",
            message="'include' injects implicit variables from the surrounding scope",
            remediation="Bind variables explicitly in the declaration instead.",
            matcher="decl_keyword",
            patterns=("include",),
        ),
        Rule(
            id="variable_injection",
            category="declaration_hazard",
            message="'variable' declarations can inject or shadow names used by the goal",
            remediation="Use explicit binders so the statement is self-contained.",
            matcher="decl_keyword",
            patterns=("variable", "variables"),
        ),
        Rule(
            id="attribute_command",
            category="declaration_hazard",
            message="global 'attribute' command mutates declarations or their compilation",
            remediation="Attributes may only be attached inline to the declaration that needs them.",
            matcher="decl_keyword",
            patterns=("attribute",),
        ),
        Rule(
            id="instance_declaration",
            category="declaration_hazard",
            message="instance declarations in the theorem corpus can hijack typeclass resolution and change what a statement means",
            remediation="Prove the result without registering local/scoped instances; instances belong to supporting libraries, not theorem modules.",
            matcher="decl_keyword",
            patterns=("instance",),
        ),
    )


DEFAULT_RULES: tuple[Rule, ...] = (
    _reliability_rules() + _code_execution_rules() + _declaration_injection_rules()
)

# Categories used by reporting and by the CLI's `--category` filter.
CATEGORIES = ("reliability", "code_execution", "path_policy", "conformance", "pinning")


@dataclass
class RuleSet:
    """A configurable set of admission rules."""

    rules: tuple[Rule, ...] = DEFAULT_RULES
    extra_forbidden_identifiers: tuple[str, ...] = ()
    extra_forbidden_namespaces: tuple[str, ...] = ()
    extra_forbidden_attributes: tuple[str, ...] = ()
    extra_forbidden_import_prefixes: tuple[str, ...] = ()
    extra_shadowed_names: tuple[str, ...] = ()
    disabled_rule_ids: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        extra: list[Rule] = []
        for name in self.extra_forbidden_identifiers:
            extra.append(
                Rule(
                    id=f"custom_identifier_{name}",
                    category="reliability",
                    message=f"identifier {name!r} is forbidden by repository policy",
                    remediation="Remove the construct; it is banned by rosettalean.toml extras.",
                    matcher="ident_exact",
                    patterns=(name,),
                )
            )
        for ns in self.extra_forbidden_namespaces:
            extra.append(
                Rule(
                    id=f"custom_namespace_{ns}",
                    category="code_execution",
                    message=f"namespace {ns!r} is forbidden by repository policy",
                    remediation="Remove the construct; it is banned by rosettalean.toml extras.",
                    matcher="ident_prefix",
                    patterns=(ns,),
                )
            )
        object.__setattr__(self, "rules", tuple(self.rules) + tuple(extra))

    def active_rules(self) -> tuple[Rule, ...]:
        disabled = set(self.disabled_rule_ids)
        return tuple(r for r in self.rules if r.id not in disabled)

    def attribute_blocklist(self) -> frozenset[str]:
        return frozenset(FORBIDDEN_ATTRIBUTES) | frozenset(self.extra_forbidden_attributes)

    def import_blocklist(self) -> tuple[str, ...]:
        return tuple(FORBIDDEN_IMPORT_PREFIXES) + tuple(self.extra_forbidden_import_prefixes)

    def shadow_blocklist(self) -> frozenset[str]:
        return frozenset(SHADOWED_BASE_NAMES) | frozenset(self.extra_shadowed_names)

    def evaluate(self, tokens: Iterable[Token]) -> list[tuple[Rule, Token]]:
        hits: list[tuple[Rule, Token]] = []
        rules = self.active_rules()
        for token in tokens:
            if token.kind in ("comment", "eof"):
                continue
            for rule in rules:
                if rule.matches(token):
                    hits.append((rule, token))
        return hits


FORBIDDEN_ATTRIBUTES = frozenset(
    {
        "command_elab",
        "term_elab",
        "tactic",
        "init",
        "builtin_init",
        "builtin_command_elab",
        "builtin_term_elab",
        "builtin_tactic",
        "builtin_simproc",
        "builtin_dsimproc",
        "macro",
        "elab",
        "implemented_by",
        "extern",
        "csimp",
        "instance",
    }
)

# Importing the metaprogramming layers turns a theorem file into a host-language
# program; the whole point of the sandbox is that these are not needed.
FORBIDDEN_IMPORT_PREFIXES = ("Lean", "Init.System", "Lake")

# Core names that a theorem file must never shadow: a local 'def Nat := ...' can
# silently change what every type annotation in the file means.
SHADOWED_BASE_NAMES = frozenset(
    """
    Nat Int Bool Char String List Option Array Prop Type Sort Quot Eq And Or Not
    True False HEq Subtype Sigma Fin Float UInt8 UInt16 UInt32 UInt64 USize
    Real ℝ Rat ℚ Complex ℂ LE LT GE GT Preorder PartialOrder LinearOrder
    BEq OfNat Add Mul Pow Sub Div Neg Inv Zero One HAdd HMul HPow HSub HDiv
    Sup Inf Finset Set Function Decidable Inhabited Nonempty
    """.split()
)

WARN_SORRY_OPTION = "warn.sorry"

SHADOW_DECLARATION_KEYWORDS = frozenset(
    {"theorem", "lemma", "def", "abbrev", "inductive", "structure", "class", "instance", "opaque", "axiom"}
)


@dataclass(frozen=True)
class Hazard:
    """A structural hazard detected on the token stream (import/attribute/shadow)."""

    rule: str
    category: str
    message: str
    remediation: str
    token: Token


def _attribute_regions(tokens: list[Token]) -> list[list[Token]]:
    """Extract the token lists inside @[...] and attribute [...] regions."""
    regions: list[list[Token]] = []
    index = 0
    length = len(tokens)
    while index < length:
        token = tokens[index]
        starts_region = (
            token.kind == "sym"
            and token.value == "@"
            and index + 1 < length
            and tokens[index + 1].kind == "sym"
            and tokens[index + 1].value == "["
        )
        if not starts_region and token.kind == "ident" and normalize_identifier(token.value) == "attribute":
            starts_region = (
                index + 1 < length
                and tokens[index + 1].kind == "sym"
                and tokens[index + 1].value == "["
            )
        if not starts_region:
            index += 1
            continue
        bracket_start = index + 1
        depth = 0
        collected: list[Token] = []
        cursor = bracket_start
        while cursor < length:
            current = tokens[cursor]
            if current.kind == "sym":
                if current.value in ("[", "(", "{"):
                    depth += 1
                elif current.value in ("]", ")", "}"):
                    depth -= 1
                    if depth == 0:
                        break
            elif current.kind == "ident" and depth >= 1:
                collected.append(current)
            cursor += 1
        regions.append(collected)
        index = cursor + 1
    return regions


def structural_hazards(
    tokens: list[Token],
    *,
    forbidden_attributes: frozenset[str] | set[str] | None = None,
    forbidden_import_prefixes: tuple[str, ...] | None = None,
    shadowed_names: frozenset[str] | set[str] | None = None,
    disabled_rules: frozenset[str] | set[str] = frozenset(),
) -> list[Hazard]:
    """Detect import/attribute/shadow hazards that need more than one token."""
    attributes = frozenset(forbidden_attributes or FORBIDDEN_ATTRIBUTES)
    imports = tuple(forbidden_import_prefixes or FORBIDDEN_IMPORT_PREFIXES)
    shadows = frozenset(shadowed_names or SHADOWED_BASE_NAMES)
    disabled = frozenset(disabled_rules)
    hazards: list[Hazard] = []

    for region in _attribute_regions(tokens):
        for token in region:
            normalized = normalize_identifier(token.value)
            short = normalized.split(".")[-1]
            if short in attributes:
                hazards.append(
                    Hazard(
                        rule="attribute_extension",
                        category="code_execution",
                        message=f"forbidden attribute '@[{short}]' registers compile-time behaviour",
                        remediation="Elaborators, tactics, macros, externs and csimp attributes are tooling, not mathematics.",
                        token=token,
                    )
                )

    resource_options = {"maxRecDepth", "maxHeartbeats", "maxSynthDepth"}
    index = 0
    length = len(tokens)
    while index < length:
        token = tokens[index]
        if token.kind == "ident" and normalize_identifier(token.value) == "set_option":
            cursor = index + 1
            # set_option <option> <value>; inline options may appear as "--option value"
            while cursor < length and tokens[cursor].kind in ("ident", "str", "num"):
                option = normalize_identifier(tokens[cursor].value).lstrip("-")
                if option in resource_options:
                    hazards.append(
                        Hazard(
                            rule="resource_bomb_option",
                            category="code_execution",
                            message=f"compiler resource-limit option {option!r} can hang or exhaust the verifier",
                            remediation="Remove resource-limit overrides from theorem files.",
                            token=tokens[cursor],
                        )
                    )
                elif option == WARN_SORRY_OPTION:
                    # `set_option warn.sorry false` silences the "declaration uses
                    # sorry" warning the kernel audit relies on, so a proof with a
                    # placeholder can compile "cleanly" (red-team P1).
                    hazards.append(
                        Hazard(
                            rule="warning_suppression",
                            category="reliability",
                            message=f"option {option!r} suppresses the compiler warning the admission audit depends on",
                            remediation="Never silence compiler warnings in theorem files; a sorry must stay visible.",
                            token=tokens[cursor],
                        )
                    )
                elif option.startswith("warn."):
                    hazards.append(
                        Hazard(
                            rule="warning_suppression",
                            category="reliability",
                            message=f"option {option!r} silences a compiler warning",
                            remediation="Warnings are admission evidence; do not silence warn.* options in theorem files.",
                            token=tokens[cursor],
                        )
                    )
                break
            index = cursor + 1
            continue
        if token.kind == "ident" and normalize_identifier(token.value) == "import":
            cursor = index + 1
            # An import statement names exactly one module, and the tokenizer
            # discards newlines, so scanning "all following ident tokens" would
            # swallow the next declarations: a `set_option warn.sorry false` or a
            # second `import Lean` written on the following line must stay visible.
            import_line = token.line
            while (
                cursor < length
                and tokens[cursor].kind == "ident"
                and tokens[cursor].line == import_line
            ):
                imported = normalize_identifier(tokens[cursor].value)
                if any(imported == prefix or imported.startswith(prefix + ".") for prefix in imports):
                    hazards.append(
                        Hazard(
                            rule="forbidden_import",
                            category="code_execution",
                            message=f"forbidden import {imported!r}: theorem files must not import the metaprogramming layers",
                            remediation="Proofs only need Mathlib mathematics imports; remove Lean/Init.System/Lake imports.",
                            token=tokens[cursor],
                        )
                    )
                cursor += 1
            index = cursor
            continue
        index += 1

    for position, token in enumerate(tokens[:-1]):
        if token.kind != "ident" or normalize_identifier(token.value) not in SHADOW_DECLARATION_KEYWORDS:
            continue
        name_token = tokens[position + 1]
        if name_token.kind != "ident":
            continue
        short = normalize_identifier(name_token.value).split(".")[-1]
        if short in shadows:
            hazards.append(
                Hazard(
                    rule="shadowed_base_name",
                    category="declaration_hazard",
                    message=f"declaration shadows core name {short!r}",
                    remediation="Rename the declaration; shadowing core types changes what the statement means.",
                    token=name_token,
                )
            )
    # `rules.disabled_rule_ids` must apply to structural hazards exactly as it does to
    # single-token rules; otherwise a manifest could not relax (for example) the
    # resource-bomb option for a repository that deliberately needs a larger budget.
    return [hazard for hazard in hazards if hazard.rule not in disabled]


@dataclass(frozen=True)
class Violation:
    """One admission finding, ready to be rendered into a review comment."""

    rule: str
    category: str
    severity: Severity
    message: str
    remediation: str
    file: str
    line: int
    column: int
    snippet: str

    def to_dict(self) -> dict:
        return {
            "rule": self.rule,
            "category": self.category,
            "severity": self.severity,
            "message": self.message,
            "remediation": self.remediation,
            "file": self.file,
            "line": self.line,
            "column": self.column,
            "snippet": self.snippet,
        }

    def render(self) -> str:
        return (
            f"{self.file}:{self.line}:{self.column}: {self.severity}: [{self.rule}] "
            f"{self.message}\n    code: {self.snippet}\n    fix:  {self.remediation}"
        )
