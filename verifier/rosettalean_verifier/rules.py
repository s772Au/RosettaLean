"""Admission rules evaluated on the Lean token stream.

Each rule has a stable id (used in review comments and CI logs), a category, one
or more match patterns, and a human remediation hint. Rules are *data*: the
default set can be extended by a downstream repository through the
`[verifier]` section of `rosettalean.toml` without patching code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Literal

from .tokenize import Token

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
        if self.matcher == "ident_exact":
            return token.kind == "ident" and any(value == p for p in self.patterns)
        if self.matcher == "ident_prefix":
            # A namespace prefix such as 'IO.' matches 'IO.x' and the bare
            # namespace 'IO' (which still exposes the IO monad in a proof file).
            for p in self.patterns:
                if value == p or value.startswith(p + "."):
                    return True
            return False
        if self.matcher == "cmd_exact":
            return token.kind == "cmd" and any(value == p for p in self.patterns)
        if self.matcher == "decl_keyword":
            return token.kind == "ident" and any(value == p for p in self.patterns)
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


DEFAULT_RULES: tuple[Rule, ...] = _reliability_rules() + _code_execution_rules()

# Categories used by reporting and by the CLI's `--category` filter.
CATEGORIES = ("reliability", "code_execution", "path_policy", "conformance", "pinning")


@dataclass
class RuleSet:
    """A configurable set of admission rules."""

    rules: tuple[Rule, ...] = DEFAULT_RULES
    extra_forbidden_identifiers: tuple[str, ...] = ()
    extra_forbidden_namespaces: tuple[str, ...] = ()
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
