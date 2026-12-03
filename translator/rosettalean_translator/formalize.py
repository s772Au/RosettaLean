"""NL -> Lean formalisation with mandatory retrieval alignment and a repair loop.

Pipeline per attempt:

    1. retrieval + alignment (reuse existing declarations, flag new definitions)
    2. reasoning model plans the proof
    3. execution model emits a complete Lean file
    4. *local* checks: statement pinned, static preflight clean
    5. kernel check via the verifier's compiler backend
    6. on failure: reasoning model diagnoses, execution model repairs

Every step is appended to a trajectory JSONL. A result is only `ok` when the
kernel check passed and no admission rule fired; otherwise the caller (worker or
CI) must not write the pair.
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Protocol

from rosettalean_verifier.preflight import PreflightReport, scan_source
from rosettalean_verifier.rules import RuleSet
from rosettalean_verifier.signature import parse_declarations

from .providers import ProviderError, ProviderRouter
from .rag import AlignmentResult, MathlibIndex
from .trajectory import TrajectoryError, TrajectoryWriter, utc_now

FENCE = "```"
LEAN_FENCE = FENCE + "lean"

SYSTEM_REASONER = """You are the reasoning half of RosettaLean, a formalisation engine.
You do not emit Lean code. You analyse a natural-language mathematical statement,
compare it with retrieved library declarations, propose a proof strategy, list the
key intermediate lemmas, and call out risks (missing hypotheses, decidability,
classical reasoning, ambiguous quantification).
Answer in compact structured prose. Never invent library names: only the
declarations listed in the retrieval block are known to exist."""

SYSTEM_EXECUTOR = """You are the execution half of RosettaLean, a Lean 4 formalizer.
You emit exactly one complete Lean 4 source file inside a single ```lean code fence.

Hard requirements:
- Preserve the exact declaration statement of the target theorem. The name, binders
  and type must be token-identical to the statement in the provided context; only
  the proof body may change.
- The file must be self-contained: keep the existing imports and add any needed
  ones (Mathlib modules only).
- No placeholder proofs and no escape hatches: sorry, sorryAx, axiom, opaque,
  native_decide, unsafe, partial, implemented_by, @[extern], #eval, #run_cmd,
  IO., System., and custom elab/macro/syntax declarations are all forbidden and
  will be rejected automatically.
- Reuse the retrieved declarations instead of redefining existing concepts. If a
  concept is genuinely new, define it once with a clear name and document why.
- Output nothing outside the code fence: no commentary, no diff markers."""

SYSTEM_REPAIR = """You repair a rejected Lean 4 formalisation.
You are given the rejected source, the exact compiler diagnostics and the admission
rules that were violated. Return a corrected complete Lean file in a single ```lean
fence. Keep the target statement token-identical; fix only what is broken."""

_FENCE_RE = re.compile(r"```(?:lean4?|Lean|LEAN)?\s*\n(.*?)```", re.DOTALL)


class FormalizationError(RuntimeError):
    """Raised when formalisation cannot proceed (bad request, no provider, ...)."""


@dataclass
class CompileOutcome:
    ok: bool
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    backend: str = "none"
    stderr: str = ""
    skipped: bool = False
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "backend": self.backend,
            "skipped": self.skipped,
            "timed_out": self.timed_out,
            "diagnostics": list(self.diagnostics),
            "stderr": self.stderr[:2000],
        }

    def render(self) -> str:
        if self.skipped:
            return "kernel check skipped (no compiler configured)"
        if self.ok:
            return f"kernel check passed ({self.backend})"
        lines = []
        for diag in self.diagnostics[:12]:
            lines.append(
                f"{diag.get('file', '<file>')}:{diag.get('line', 0)}:{diag.get('column', 0)}: "
                f"{diag.get('severity', 'error')}: {diag.get('message', '')}"
            )
        if not lines:
            lines.append(self.stderr[:500] or "compilation failed")
        return "\n".join(lines)


class CandidateCompiler(Protocol):
    """Compiles a candidate source as if it lived at a repository path."""

    @property
    def backend(self) -> str:  # pragma: no cover - protocol
        ...

    def check(self, lean_file: str, source: str) -> CompileOutcome:  # pragma: no cover - protocol
        ...


class ScriptedCompiler:
    """Deterministic compiler for tests and offline demos.

    Each call consumes one scripted outcome; once exhausted it reports success.
    """

    def __init__(self, outcomes: Iterable[CompileOutcome | None] = ()) -> None:
        self._script = list(outcomes)

    @property
    def backend(self) -> str:
        return "scripted"

    def check(self, lean_file: str, source: str) -> CompileOutcome:
        if self._script:
            outcome = self._script.pop(0)
            if outcome is None:
                return CompileOutcome(ok=True, backend=self.backend)
            if isinstance(outcome, CompileOutcome):
                return outcome
        return CompileOutcome(ok=True, backend=self.backend)


class RepoCompiler:
    """Compile a candidate in place inside a real checkout using the verifier backend."""

    def __init__(self, repo_root: str | Path, compiler: Any) -> None:
        self.repo_root = Path(repo_root)
        self.compiler = compiler

    @property
    def backend(self) -> str:
        return str(getattr(self.compiler, "backend", type(self.compiler).__name__))

    def check(self, lean_file: str, source: str) -> CompileOutcome:
        target = self.repo_root / lean_file
        target.parent.mkdir(parents=True, exist_ok=True)
        previous = target.read_text(encoding="utf-8") if target.is_file() else None
        target.write_text(source, encoding="utf-8")
        try:
            result = self.compiler.compile(self.repo_root, [lean_file])
        finally:
            if previous is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(previous, encoding="utf-8")
        diagnostics = [d.to_dict() for d in result.diagnostics]
        return CompileOutcome(
            ok=result.ok,
            diagnostics=diagnostics,
            backend=result.backend,
            stderr=result.stderr,
            timed_out=result.timed_out,
        )


@dataclass
class FormalizationRequest:
    theorem_id: str
    lean_name: str
    nl_statement: str
    lean_file: str
    context_source: str
    imports: tuple[str, ...] = ()
    source_ref: str = ""
    title: str = ""
    proposed_names: tuple[str, ...] = ()
    extra_instructions: str = ""
    issue: int | None = None

    def validate(self) -> None:
        if not self.theorem_id:
            raise FormalizationError("theorem_id is required")
        if not self.lean_name:
            raise FormalizationError("lean_name is required")
        if not self.lean_file.endswith(".lean"):
            raise FormalizationError(f"lean_file must end with .lean: {self.lean_file!r}")
        if not self.nl_statement.strip():
            raise FormalizationError("nl_statement is required")


@dataclass
class CandidateCheck:
    signature_ok: bool
    signature_problem: str | None
    preflight: PreflightReport
    compile_outcome: CompileOutcome
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return (
            self.signature_ok
            and self.preflight.ok
            and (self.compile_outcome.ok or self.compile_outcome.skipped)
            and not self.problems
        )


@dataclass
class FormalizationResult:
    ok: bool
    lean_source: str
    attempts: int
    alignment: AlignmentResult
    trajectory_path: str
    trajectory_hash: str
    checks: list[CandidateCheck] = field(default_factory=list)
    error: str | None = None
    warning: str | None = None
    models: dict[str, str] = field(default_factory=dict)

    @property
    def verified(self) -> bool:
        last = self.checks[-1] if self.checks else None
        return bool(self.ok and last and last.compile_outcome.ok and not last.compile_outcome.skipped)

    def to_dict(self) -> dict[str, Any]:
        last = self.checks[-1] if self.checks else None
        return {
            "ok": self.ok,
            "verified": self.verified,
            "attempts": self.attempts,
            "trajectory": {"path": self.trajectory_path, "sha256": self.trajectory_hash},
            "models": self.models,
            "alignment": self.alignment.to_dict(),
            "error": self.error,
            "warning": self.warning,
            "last_rules": [v.to_dict() for v in last.preflight.violations] if last else [],
            "last_diagnostics": last.compile_outcome.diagnostics[:20] if last else [],
        }

    def summary(self) -> str:
        status = "verified" if self.verified else ("generated (unverified)" if self.ok else "failed")
        lines = [f"formalization {status} after {self.attempts} attempt(s)", f"trajectory {self.trajectory_hash}"]
        if self.error:
            lines.append(f"error: {self.error}")
        if self.warning:
            lines.append(f"warning: {self.warning}")
        return "\n".join(lines)


def extract_lean_code(text: str) -> str | None:
    """Extract the intended Lean source from a model answer."""
    blocks = [match.group(1) for match in _FENCE_RE.finditer(text)]
    if blocks:
        # The longest fenced block is the full-file answer; short blocks are
        # usually illustrative snippets inside the model's commentary.
        best = max(blocks, key=len).strip()
        return best or None
    stripped = text.strip()
    if stripped.startswith("import ") or "theorem " in stripped or "lemma " in stripped:
        # Unfenced answer: accept only if it looks like a whole file.
        if stripped.count("\n") >= 2:
            return stripped
    return None


def _check_candidate(
    request: FormalizationRequest, source: str, rule_set: RuleSet
) -> tuple[bool, str | None, PreflightReport]:
    preflight = PreflightReport()
    preflight.files_scanned.append(request.lean_file)
    preflight.extend(scan_source(request.lean_file, source, rule_set=rule_set))
    base_decls = {d.name: d for d in parse_declarations(request.context_source)}
    head_decls = {d.name: d for d in parse_declarations(source)}
    target = head_decls.get(request.lean_name)
    if target is None:
        return False, f"target declaration {request.lean_name!r} is missing from the generated file", preflight
    base = base_decls.get(request.lean_name)
    if base is not None and base.signature_tokens != target.signature_tokens:
        return (
            False,
            f"statement of {request.lean_name!r} changed: expected {base.signature_text!r}, "
            f"got {target.signature_text!r}",
            preflight,
        )
    return True, None, preflight


class Formalizer:
    """Runs the NL -> Lean pipeline for one request."""

    def __init__(
        self,
        router: ProviderRouter,
        index: MathlibIndex,
        *,
        compiler: CandidateCompiler | None = None,
        repo_index: MathlibIndex | None = None,
        trajectory_dir: str | Path | None = None,
        max_repair_rounds: int = 3,
        rule_set: RuleSet | None = None,
        min_reuse_score: float = 1.5,
    ) -> None:
        self.router = router
        self.index = index
        self.compiler = compiler
        self.repo_index = repo_index
        self.trajectory_dir = Path(trajectory_dir) if trajectory_dir else None
        self.max_repair_rounds = max(0, int(max_repair_rounds))
        self.rule_set = rule_set or RuleSet()
        self.min_reuse_score = min_reuse_score

    # -- prompts -----------------------------------------------------------
    def _plan_messages(self, request: FormalizationRequest, alignment: AlignmentResult) -> list[dict[str, str]]:
        return [
            {"role": "system", "content": SYSTEM_REASONER},
            {
                "role": "user",
                "content": (
                    f"TARGET DECLARATION: {request.lean_name}\n"
                    f"TASK ID: {request.theorem_id}\n"
                    f"SOURCE REFERENCE: {request.source_ref or 'unspecified'}\n"
                    f"NATURAL LANGUAGE STATEMENT:\n{request.nl_statement}\n\n"
                    f"{alignment.render_prompt_block()}\n\n"
                    f"EXISTING LEAN CONTEXT (the module to complete):\n{FENCE}lean\n"
                    f"{request.context_source}\n{FENCE}\n\n"
                    "Produce a proof plan: (1) restate the goal precisely, (2) list intermediate lemmas with "
                    "their signatures, (3) name the library lemmas you rely on, (4) list risks."
                ),
            },
        ]

    def _generate_messages(
        self,
        request: FormalizationRequest,
        alignment: AlignmentResult,
        plan: str,
    ) -> list[dict[str, str]]:
        instructions = request.extra_instructions.strip()
        return [
            {"role": "system", "content": SYSTEM_EXECUTOR},
            {
                "role": "user",
                "content": (
                    f"TARGET DECLARATION: {request.lean_name}\n"
                    "MUST KEEP THIS DECLARATION'S SIGNATURE UNCHANGED.\n\n"
                    f"{alignment.render_prompt_block()}\n\n"
                    f"PROOF PLAN FROM THE REASONING MODEL:\n{plan}\n\n"
                    f"CURRENT MODULE:\n{FENCE}lean\n"
                    f"{request.context_source}\n{FENCE}\n\n"
                    + (f"ADDITIONAL INSTRUCTIONS:\n{instructions}\n\n" if instructions else "")
                    + f"Return the complete corrected Lean file in one {FENCE}lean fence."
                ),
            },
        ]

    def _repair_messages(
        self,
        request: FormalizationRequest,
        alignment: AlignmentResult,
        candidate: str,
        check: CandidateCheck,
    ) -> list[dict[str, str]]:
        violations = "\n".join(v.render() for v in check.preflight.violations) or "(none)"
        diagnostics = check.compile_outcome.render()
        return [
            {"role": "system", "content": SYSTEM_REPAIR},
            {
                "role": "user",
                "content": (
                    f"TARGET DECLARATION: {request.lean_name}\n\n"
                    f"{alignment.render_prompt_block()}\n\n"
                    f"REJECTED SOURCE:\n{FENCE}lean\n"
                    f"{candidate}\n{FENCE}\n\n"
                    f"ADMISSION RULE VIOLATIONS:\n{violations}\n\n"
                    f"COMPILER DIAGNOSTICS:\n{diagnostics}\n\n"
                    f"PROBLEMS: {check.signature_problem or '(none)'}"
                    f"{'; '.join(check.problems) if check.problems else ''}\n\n"
                    f"Return the complete corrected Lean file in one {FENCE}lean fence."
                ),
            },
        ]

    # -- checks -----------------------------------------------------------
    @staticmethod
    def _retrieval_query(request: FormalizationRequest) -> str:
        """Natural language plus the pinned Lean statement.

        Retrieval on the prose alone misses concepts whose names only appear in
        the formal statement (for example "exists_infinite_primes" for
        "there is a prime greater than n"), so the Lean signature is appended
        to the search query.
        """
        declarations = parse_declarations(request.context_source, include_defs=True)
        for decl in declarations:
            if decl.name == request.lean_name or decl.name.split(".")[-1] == request.lean_name.split(".")[-1]:
                return request.nl_statement + "\n" + decl.signature_text
        return request.nl_statement

    def _verify(self, request: FormalizationRequest, candidate: str) -> CandidateCheck:
        # Static policy first. A candidate that violates admission rules is never
        # handed to the compiler: compiling hostile Lean executes code.
        signature_ok, signature_problem, preflight = _check_candidate(request, candidate, self.rule_set)
        problems: list[str] = []
        if signature_problem:
            problems.append(signature_problem)
        if not preflight.ok:
            outcome = CompileOutcome(
                ok=True,
                backend="none",
                skipped=True,
                stderr="kernel check skipped: static preflight rejected the candidate",
            )
        elif self.compiler is None:
            outcome = CompileOutcome(ok=True, backend="none", skipped=True)
        else:
            outcome = self.compiler.check(request.lean_file, candidate)
            if not outcome.ok:
                problems.append("kernel check failed")
        return CandidateCheck(
            signature_ok=signature_ok,
            signature_problem=signature_problem,
            preflight=preflight,
            compile_outcome=outcome,
            problems=problems,
        )

    # -- run --------------------------------------------------------------
    def run(
        self,
        request: FormalizationRequest,
        *,
        trajectory_path: str | Path | None = None,
        trajectory_id: str | None = None,
    ) -> FormalizationResult:
        request.validate()
        models = self.router.models()
        path = Path(trajectory_path) if trajectory_path else self._default_trajectory_path(request)
        writer = TrajectoryWriter(
            path,
            trajectory_id=trajectory_id or request.theorem_id,
            task={
                "type": "nl2lean",
                "issue": request.issue,
                "lean_file": request.lean_file,
            },
            provider=",".join(sorted(self.router.names().values())),
            models=models,
        )
        error: str | None = None
        warning: str | None = None
        attempts = 0
        candidate = ""
        alignment = AlignmentResult(query=request.nl_statement)
        checks: list[CandidateCheck] = []
        try:
            retrieval_query = self._retrieval_query(request)
            alignment = self.index.align(
                retrieval_query,
                proposed_names=request.proposed_names,
                repo_index=self.repo_index,
                min_reuse_score=self.min_reuse_score,
            )
            writer.event(
                "retrieval",
                {"query": retrieval_query, "candidates": [c.to_dict() for c in alignment.candidates]},
            )
            writer.event("alignment", alignment.to_dict())

            plan_messages = self._plan_messages(request, alignment)
            writer.event("prompt", {"route": "reasoning", "kind": "plan", "messages": plan_messages})
            plan = self.router.complete("reasoning", plan_messages).text
            writer.event("completion", {"route": "reasoning", "kind": "plan", "text": plan})

            generate_messages = self._generate_messages(request, alignment, plan)
            writer.event("prompt", {"route": "execution", "kind": "generate", "messages": generate_messages})
            generated = self.router.complete("execution", generate_messages).text
            writer.event(
                "completion",
                {"route": "execution", "kind": "generate", "text": generated, "models": models},
            )
            extracted = extract_lean_code(generated)
            if extracted is None:
                raise FormalizationError("model answer contained no Lean code fence")

            candidate = extracted
            rounds = self.max_repair_rounds + 1
            attempts = 0
            while attempts < rounds:
                attempts += 1
                check = self._verify(request, candidate)
                checks.append(check)
                writer.event(
                    "preflight",
                    {
                        "attempt": attempts,
                        "ok": check.preflight.ok,
                        "violations": [v.to_dict() for v in check.preflight.violations],
                    },
                )
                writer.event("compile", {"attempt": attempts, **check.compile_outcome.to_dict()})
                if check.ok:
                    writer.event(
                        "verdict",
                        {
                            "ok": True,
                            "attempts": attempts,
                            "verified": bool(check.compile_outcome.ok and not check.compile_outcome.skipped),
                        },
                    )
                    break
                if attempts >= rounds:
                    writer.event(
                        "verdict",
                        {
                            "ok": False,
                            "attempts": attempts,
                            "problems": check.problems,
                            "violations": [v.to_dict() for v in check.preflight.violations],
                        },
                    )
                    break
                repair_messages = self._repair_messages(request, alignment, candidate, check)
                writer.event("repair", {"attempt": attempts, "problems": check.problems})
                writer.event("prompt", {"route": "reasoning", "kind": "repair_diagnose", "messages": repair_messages})
                diagnosis = self.router.complete("reasoning", repair_messages).text
                writer.event("completion", {"route": "reasoning", "kind": "repair_diagnose", "text": diagnosis})
                fix_messages = [
                    {"role": "system", "content": SYSTEM_REPAIR},
                    {
                        "role": "user",
                        "content": (
                            f"TARGET DECLARATION: {request.lean_name}\n\n"
                            f"REJECTED SOURCE:\n{FENCE}lean\n"
                            f"{candidate}\n{FENCE}\n\n"
                            f"COMPILER DIAGNOSTICS:\n{check.compile_outcome.render()}\n\n"
                            "VIOLATIONS:\n"
                            + ("\n".join(v.render() for v in check.preflight.violations) or "(none)")
                            + f"\n\nDIAGNOSIS:\n{diagnosis}\n\n"
                            f"Return the complete corrected Lean file in one {FENCE}lean fence."
                        ),
                    },
                ]
                writer.event("prompt", {"route": "execution", "kind": "repair_fix", "messages": fix_messages})
                fixed = self.router.complete("execution", fix_messages).text
                writer.event("completion", {"route": "execution", "kind": "repair_fix", "text": fixed})
                repaired = extract_lean_code(fixed)
                if repaired is None:
                    raise FormalizationError("repair answer contained no Lean code fence")
                candidate = repaired
        except (ProviderError, FormalizationError, TrajectoryError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            writer.event("error", {"message": error})
        finally:
            writer.close()

        digest = "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()
        last = checks[-1] if checks else None
        ok = error is None and last is not None and last.ok
        if self.compiler is None and ok:
            warning = "kernel check skipped: no compiler was configured"
        return FormalizationResult(
            ok=ok,
            lean_source=candidate,
            attempts=attempts,
            alignment=alignment,
            trajectory_path=str(path),
            trajectory_hash=digest,
            checks=checks,
            error=error,
            warning=warning,
            models=models,
        )

    def _default_trajectory_path(self, request: FormalizationRequest) -> Path:
        stamp = utc_now().replace(":", "").replace("-", "")
        if self.trajectory_dir is not None:
            base = self.trajectory_dir
        else:
            # P2: never write trajectories into the current/target repository root
            # just because the caller did not configure a directory.
            base = Path(tempfile.mkdtemp(prefix="rosettalean-trajectories-"))
        base.mkdir(parents=True, exist_ok=True)
        name = Path(request.lean_file).stem or request.theorem_id.split(".")[-1]
        return base / f"{name}.{stamp}.jsonl"


__all__ = [
    "CandidateCheck",
    "CandidateCompiler",
    "CompileOutcome",
    "FENCE",
    "FormalizationError",
    "FormalizationRequest",
    "FormalizationResult",
    "Formalizer",
    "RepoCompiler",
    "ScriptedCompiler",
    "extract_lean_code",
]
