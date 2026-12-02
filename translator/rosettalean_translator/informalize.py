"""Lean -> NL: render a structured mathematical narrative, not a tactic transcript.

The narrative is derived from the Proof DAG (which project lemmas exist, dependency
depth, infrastructure reuse, compression) and the proof-state tree emitted by
lean_meta. The renderer is deterministic and offline; an optional LLM pass may add
prose to the proof-idea section, guarded against tactic dumps.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .providers import ProviderError, ProviderRouter

TACTIC_LINE_RE = re.compile(
    r"^[\s·|]*(?:case|next|simp|simpa|rw|rewrite|exact|apply|intro|intros|refine|obtain|"
    r"have|let|calc|constructor|induction|cases|rcases|split|use|show|assumption|"
    r"exfalso|contradiction|trivial|done)[\s(]",
    re.IGNORECASE,
)

LATEX_SYMBOLS = {
    "∀": r"\forall ",
    "∃": r"\exists ",
    "→": r"\to ",
    "↔": r"\leftrightarrow ",
    "∧": r"\land ",
    "∨": r"\lor ",
    "¬": r"\neg ",
    "≤": r"\leq ",
    "≥": r"\geq ",
    "≠": r"\neq ",
    "∈": r"\in ",
    "∉": r"\notin ",
    "⊆": r"\subseteq ",
    "∪": r"\cup ",
    "∩": r"\cap ",
    "∑": r"\sum ",
    "∏": r"\prod ",
    "≡": r"\equiv ",
    "λ": r"\lambda ",
    "ℕ": r"\mathbb{N}",
    "ℤ": r"\mathbb{Z}",
    "ℚ": r"\mathbb{Q}",
    "ℝ": r"\mathbb{R}",
    "ℂ": r"\mathbb{C}",
    "∘": r"\circ ",
    "∅": r"\emptyset ",
    "∣": r"\mid ",
    "⊢": r"\vdash ",
}

BT = chr(96)
FENCE = BT * 3
LEAN_FENCE = FENCE + "lean"
_FENCE_STRIP_RE = re.compile(FENCE + "([^" + FENCE + "]*?)" + FENCE, re.DOTALL)
_INLINE_CODE_RE = re.compile(BT + "[^" + BT + "\\n]*" + BT)


class NarrativeError(ValueError):
    """Raised when generated prose degenerates into a tactic dump."""


def lean_to_latex(expression: str) -> str:
    """Best-effort LaTeX rendering of a Lean type/term string."""
    text = expression
    for symbol, latex in LATEX_SYMBOLS.items():
        text = text.replace(symbol, latex)
    text = text.replace("->", r"\to ").replace("<-", r"\leftarrow ")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def display_math(expression: str) -> str:
    return "$$ " + lean_to_latex(expression) + " $$"


def strip_code(markdown: str) -> str:
    """Remove fenced code blocks and inline code before tactic-dump analysis."""
    markdown = _FENCE_STRIP_RE.sub("", markdown)
    markdown = _INLINE_CODE_RE.sub("", markdown)
    return markdown


def count_tactic_lines(markdown: str) -> int:
    body = strip_code(markdown)
    return sum(1 for line in body.splitlines() if TACTIC_LINE_RE.match(line))


def validate_narrative(markdown: str, *, max_tactic_ratio: float = 0.05) -> None:
    """Reject a narrative that is effectively a tactic transcript."""
    if "## " not in markdown:
        raise NarrativeError("narrative has no structural sections (## headings are required)")
    body = strip_code(markdown)
    non_empty = [line for line in body.splitlines() if line.strip()]
    tactics = count_tactic_lines(markdown)
    if tactics > 3 and tactics / max(1, len(non_empty)) > max_tactic_ratio:
        raise NarrativeError(
            f"narrative contains {tactics} tactic transcript lines out of {len(non_empty)}; "
            "it must explain the mathematics, not replay the tactic script"
        )


@dataclass
class InformalizationRequest:
    theorem_id: str
    lean_name: str
    lean_source: str
    nl_statement: str = ""
    title: str = ""
    source_ref: str = ""
    dag: dict[str, Any] | None = None
    proof_tree: dict[str, Any] | None = None
    contributors: list[dict[str, Any]] = field(default_factory=list)
    joint_attribution: str = ""
    trajectory_hash: str = ""
    dag_hash: str = ""

    def validate(self) -> None:
        if not self.lean_name:
            raise NarrativeError("lean_name is required")
        if not self.lean_source.strip():
            raise NarrativeError("lean_source is required")


@dataclass
class InformalizationResult:
    markdown: str
    used_dag: bool
    used_proof_tree: bool
    provider_used: bool
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "used_dag": self.used_dag,
            "used_proof_tree": self.used_proof_tree,
            "provider_used": self.provider_used,
            "warning": self.warning,
            "sections": re.findall(r"^## (.+)$", self.markdown, flags=re.MULTILINE),
            "chars": len(self.markdown),
        }


SYSTEM_NARRATOR = """You are the narrative half of RosettaLean, a mathematical expositor.
You turn a machine-checked proof into prose a mathematician can read.
Rules:
- Never dump tactics. Explain *why* a step is true, not which tactic closed it.
- Every claim must be grounded in the supplied Proof DAG or proof-state tree; do not
  invent lemmas that are not listed.
- Use LaTeX for formulas (inline $...$ and display $$...$$).
- Keep the requested section short (2-4 paragraphs) and structured."""


def _summary_statement(request: InformalizationRequest) -> str:
    target = (request.dag or {}).get("target", {}) if request.dag else {}
    statement = target.get("statement") or ""
    if request.nl_statement:
        return request.nl_statement
    if statement:
        return "Formally: " + statement
    decl = _declaration_signature(request.lean_source, request.lean_name)
    return decl or "See the Lean source for the exact statement."


def _declaration_signature(source: str, name: str) -> str | None:
    from rosettalean_verifier.signature import parse_declarations

    decls = parse_declarations(source, include_defs=True)
    for decl in decls:
        if decl.name == name:
            return decl.signature_text
    for decl in decls:
        if decl.name.split(".")[-1] == name.split(".")[-1]:
            return decl.signature_text
    return None


def code(text: str) -> str:
    """Inline-code span without embedding a literal backtick in this source file."""
    return BT + text + BT


class Informalizer:
    """Deterministic Proof-DAG -> Markdown renderer with optional LLM enrichment."""

    def __init__(
        self,
        router: ProviderRouter | None = None,
        *,
        enrich: bool = False,
        max_infrastructure: int = 24,
        max_nodes: int = 40,
    ) -> None:
        self.router = router
        self.enrich = enrich and router is not None
        self.max_infrastructure = max_infrastructure
        self.max_nodes = max_nodes

    # -- deterministic sections -------------------------------------------
    def _render_statement(self, request: InformalizationRequest, statement: str) -> list[str]:
        lines = ["## Informal statement", ""]
        if request.nl_statement:
            lines.append(request.nl_statement.strip())
            lines.append("")
            if statement and statement != request.nl_statement:
                lines.append(display_math(statement))
                lines.append("")
        else:
            lines.append(display_math(statement))
            lines.append("")
        lines.append(
            f"The Lean declaration {code(request.lean_name)} is kernel-checked. "
            "This document is generated from its Proof DAG and proof-state tree; "
            "the formal artifact is authoritative."
        )
        lines.append("")
        return lines

    def _dag_metrics(self, dag: dict[str, Any]) -> dict[str, Any]:
        nodes = dag.get("nodes", []) or []
        project_nodes = [n for n in nodes if n.get("layer") == "project"]
        deepest = max((int(n.get("depth", 0)) for n in nodes), default=0)
        return {
            "nodes": len(nodes),
            "project": len(project_nodes),
            "max_depth": deepest,
            "edges": len(dag.get("edges", []) or []),
            "infrastructure": len(dag.get("sbom", {}).get("infrastructure", []) or []),
        }

    def _render_idea(
        self, request: InformalizationRequest, metrics: dict[str, Any], extra: str | None
    ) -> list[str]:
        lines = ["## Proof idea", ""]
        if extra:
            lines.append(extra.strip())
            lines.append("")
        lines.append(
            f"The proof of {code(request.lean_name)} reduces the goal through "
            f"{metrics['project']} in-repository declaration(s) at a maximum dependency depth of "
            f"{metrics['max_depth']}, reusing {metrics['infrastructure']} library result(s) from the "
            "infrastructure layer. The attribution engine treats the library facts as shared material "
            "(SBOM) and only the project layer as authorial contribution."
        )
        lines.append("")
        return lines

    def _render_key_lemmas(self, request: InformalizationRequest) -> list[str]:
        lines = ["## Key lemmas and their role", ""]
        dag = request.dag or {}
        nodes = [n for n in (dag.get("nodes") or []) if n.get("layer") == "project" and not n.get("is_root")]
        nodes.sort(key=lambda n: (int(n.get("depth", 0)), -int(n.get("fanout", 0)), str(n.get("id"))))
        if not nodes:
            lines.append("No in-repository helper declarations were needed: the proof closes the goal directly.")
            lines.append("")
            return lines
        for node in nodes[: self.max_nodes]:
            name = str(node.get("id"))
            fanout = int(node.get("fanout", 0))
            proof_size = int(node.get("proof_size", 0))
            statement_size = int(node.get("statement_size", 0))
            ratio = (statement_size / proof_size) if proof_size else 0.0
            lines.append(f"### {code(name)}")
            lines.append("")
            lines.append(
                f"* layer: {node.get('layer')}, kind: {node.get('kind')}, dependency depth: {node.get('depth')}\n"
                f"* proof AST size: {proof_size} node(s), statement AST size: {statement_size} node(s)\n"
                f"* reused by {fanout} later declaration(s); compression ratio {ratio:.2f}"
            )
            lines.append("")
            lines.append("<details>")
            lines.append(f"<summary>Dependencies of {name}</summary>")
            lines.append("")
            deps = node.get("depends_on") or []
            if deps:
                for dep in deps:
                    lines.append(f"- {code(dep)}")
            else:
                lines.append("- none (leaf of the project layer)")
            lines.append("")
            lines.append("</details>")
            lines.append("")
        return lines

    def _render_proof_tree(self, request: InformalizationRequest) -> list[str]:
        lines = ["## Proof state tree", ""]
        tree = request.proof_tree or {}
        root = tree.get("tree") or tree.get("root")
        if not root:
            lines.append("No proof-state tree artifact was supplied; the narrative falls back to the Proof DAG only.")
            lines.append("")
            return lines

        def render_node(node: dict[str, Any], depth: int) -> None:
            goal = str(node.get("goal", "")).strip()
            tactic = str(node.get("tactic", "")).strip()
            children = node.get("children") or []
            if depth == 0:
                lines.append("The top-level goal is")
                lines.append("")
                lines.append(display_math(goal))
                lines.append("")
            else:
                indent = "  " * (depth - 1)
                label = tactic or f"subgoal {node.get('id', depth)}"
                suffix = f" -- goal: {code(goal)}" if goal else ""
                lines.append(f"{indent}- **{label}**{suffix}")
            for child in children:
                render_node(child, depth + 1)

        render_node(root, 0)
        lines.append("")
        lines.append("<details>")
        lines.append("<summary>How to read this tree</summary>")
        lines.append("")
        lines.append(
            "Each node is a proof state: the label names the step that transformed the goal, "
            "and its children are the subgoals that step produced. The tree is extracted from the "
            "elaborator's info tree, so it reflects the real goal stack, not a re-reading of the source."
        )
        lines.append("")
        lines.append("</details>")
        lines.append("")
        return lines

    def _render_sbom(self, request: InformalizationRequest) -> list[str]:
        lines = ["## Infrastructure dependencies (SBOM)", ""]
        dag = request.dag or {}
        infra = list((dag.get("sbom") or {}).get("infrastructure") or [])
        if not infra:
            lines.append("The proof did not reference commonly-provided library material.")
            lines.append("")
            return lines
        lines.append(
            "These declarations are provided by external libraries (typically Mathlib). "
            "They are not attributed to any contributor and are listed for reproducibility."
        )
        lines.append("")
        lines.append("<details>")
        lines.append(f"<summary>{len(infra)} declaration(s)</summary>")
        lines.append("")
        for name in infra[: self.max_infrastructure]:
            lines.append(f"- {code(name)}")
        if len(infra) > self.max_infrastructure:
            lines.append(f"- ... and {len(infra) - self.max_infrastructure} more in the SBOM artifact")
        lines.append("")
        lines.append("</details>")
        lines.append("")
        return lines

    def _render_attribution(self, request: InformalizationRequest) -> list[str]:
        lines = ["## Attribution", ""]
        if request.contributors:
            lines.append("Generated from the Proof DAG and git history (descending contribution score):")
            lines.append("")
            for index, contributor in enumerate(request.contributors, start=1):
                name = contributor.get("name", "unknown")
                score = contributor.get("score", 0)
                lines.append(f"{index}. **{name}** -- score {float(score):.2f}")
            lines.append("")
        else:
            lines.append("No attribution data was supplied for this module.")
            lines.append("")
        if request.joint_attribution:
            lines.append(f"Joint signature: **{request.joint_attribution}**")
            lines.append("")
        if request.trajectory_hash:
            lines.append(f"Producing trajectory: {code(request.trajectory_hash)}")
            lines.append("")
        if request.dag_hash:
            lines.append(f"Proof DAG artifact: {code(request.dag_hash)}")
            lines.append("")
        return lines

    def _render_references(self, request: InformalizationRequest) -> list[str]:
        lines = ["## References", ""]
        reference = request.source_ref.strip() or "No external reference was recorded for this module."
        lines.append(reference)
        lines.append("")
        return lines

    # -- LLM enrichment ----------------------------------------------------
    def _enrich_idea(
        self, request: InformalizationRequest, metrics: dict[str, Any]
    ) -> tuple[str | None, str | None]:
        if not self.enrich or self.router is None:
            return None, None
        dag = request.dag or {}
        node_lines = []
        for node in (dag.get("nodes") or [])[: self.max_nodes]:
            node_lines.append(
                f"- {node.get('id')} [{node.get('kind')}, depth {node.get('depth')}, "
                f"fanout {node.get('fanout')}, proof_size {node.get('proof_size')}]"
            )
        tree = request.proof_tree or {}
        root = tree.get("tree") or tree.get("root") or {}
        goal = str(root.get("goal", ""))[:400]
        messages = [
            {"role": "system", "content": SYSTEM_NARRATOR},
            {
                "role": "user",
                "content": (
                    f"Theorem: {request.lean_name}\n"
                    f"Natural-language statement: {request.nl_statement or '(unknown)'}\n"
                    f"Lean statement: {_declaration_signature(request.lean_source, request.lean_name) or '(unknown)'}\n"
                    f"Top goal: {goal or '(unknown)'}\n"
                    "DAG nodes:\n" + ("\n".join(node_lines) or "(none)") + "\n\n"
                    "Write 2-3 paragraphs of mathematical intuition for this proof. "
                    "Do not mention tactics unless unavoidable. Use LaTeX for formulas."
                ),
            },
        ]
        try:
            completion = self.router.complete("reasoning", messages)
        except ProviderError as exc:
            return None, f"narrative enrichment failed: {exc}"
        text = completion.text.strip()
        if not text:
            return None, "narrative enrichment returned an empty answer"
        try:
            validate_narrative("## Proof idea\n\n" + text)
        except NarrativeError as exc:
            return None, f"narrative enrichment rejected by guard: {exc}"
        return text, None

    # -- public API --------------------------------------------------------
    def render(self, request: InformalizationRequest) -> InformalizationResult:
        request.validate()
        statement = _summary_statement(request)
        metrics = self._dag_metrics(request.dag or {})
        idea_extra, warning = self._enrich_idea(request, metrics)
        title = request.title.strip() or request.lean_name.split(".")[-1].replace("_", " ")

        lines: list[str] = [f"# {title}", ""]
        lines += self._render_statement(request, statement)
        lines += self._render_idea(request, metrics, idea_extra)
        lines += self._render_key_lemmas(request)
        lines += self._render_proof_tree(request)
        lines += self._render_sbom(request)
        lines += self._render_attribution(request)
        lines += self._render_references(request)
        markdown = "\n".join(lines).rstrip() + "\n"
        validate_narrative(markdown)
        return InformalizationResult(
            markdown=markdown,
            used_dag=bool(request.dag),
            used_proof_tree=bool((request.proof_tree or {}).get("tree")),
            provider_used=idea_extra is not None,
            warning=warning,
        )


__all__ = [
    "FENCE",
    "InformalizationRequest",
    "InformalizationResult",
    "Informalizer",
    "NarrativeError",
    "code",
    "count_tactic_lines",
    "display_math",
    "lean_to_latex",
    "strip_code",
    "validate_narrative",
]
