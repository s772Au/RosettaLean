"""The admission pipeline: everything a PR must pass before merge.

Stages are ordered so that no compilation happens before the static policy has
cleared the patch:

    1. manifest          - the repository declares a valid policy
    2. preflight         - forbidden constructs in changed Lean code
    3. path policy       - protected files and path traversal
    4. signature pinning - theorem statements are frozen
    5. kernel check      - netless, resource-bounded compilation
    6. pair conformance  - narrative + frontmatter + trajectory hash
    7. (optional) attribution freshness, injected by the Action

Every stage yields a `StageResult`; the report is JSON-serialisable so the
Action can publish it in a PR comment and the worker can print it locally.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from .diff import FilePatch, parse_diff, protected_file_violations
from .gitutil import is_git_repo, rev_parse, show_blob
from .manifest import Manifest, ManifestError
from .pairs import check_pr, check_repository
from .preflight import check_files, check_patches
from .rules import RuleSet, Violation
from .sandbox import Compiler, SandboxUnavailable, detect_toolchain, select_compiler
from .signature import compare_signatures
from .schema import utc_now

ViolationHook = Callable[[], list[Violation]]


@dataclass
class StageResult:
    name: str
    status: str  # pass | fail | skip
    summary: str
    violations: list[Violation] = field(default_factory=list)
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
            "details": self.details,
            "violations": [v.to_dict() for v in self.violations],
        }


@dataclass
class AdmissionReport:
    stages: list[StageResult] = field(default_factory=list)
    generated_at: str = field(default_factory=utc_now)
    base_rev: str | None = None
    head_rev: str | None = None
    toolchain: str | None = None
    strict: bool = True

    @property
    def ok(self) -> bool:
        return all(stage.status in ("pass", "skip") for stage in self.stages)

    @property
    def violations(self) -> list[Violation]:
        return [v for stage in self.stages for v in stage.violations]

    def stage(self, name: str) -> StageResult | None:
        for stage in self.stages:
            if stage.name == name:
                return stage
        return None

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "generated_at": self.generated_at,
            "base_rev": self.base_rev,
            "head_rev": self.head_rev,
            "toolchain": self.toolchain,
            "strict": self.strict,
            "stages": [s.to_dict() for s in self.stages],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False)

    def render(self) -> str:  # pragma: no cover - formatting helper
        icons = {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}
        lines = [f"admission: {'OK' if self.ok else 'REJECTED'}"]
        for stage in self.stages:
            lines.append(f"  [{icons.get(stage.status, stage.status)}] {stage.name}: {stage.summary}")
            for violation in stage.violations:
                lines.append("      " + violation.render().replace("\n", "\n      "))
        return "\n".join(lines)


@dataclass
class AdmissionContext:
    root: Path
    manifest: Manifest
    diff_text: str | None = None
    base_rev: str | None = None
    changed_files: list[str] = field(default_factory=list)
    author: str | None = None
    author_is_maintainer: bool = False
    strict: bool = True
    compiler_preference: str = "auto"
    skip_compile: bool = False
    all_pairs: bool = False
    rule_set: RuleSet = field(default_factory=RuleSet)
    attribution_check: ViolationHook | None = None
    compiler: Compiler | None = None

    def head_loader(self, path: str) -> str | None:
        candidate = self.root / path
        if candidate.is_file():
            try:
                return candidate.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None
        return None

    def base_loader(self, path: str) -> str | None:
        if not self.base_rev:
            return None
        return show_blob(self.root, self.base_rev, path)


def _stage(name: str, summary: str, violations: list[Violation], *, details: dict | None = None) -> StageResult:
    status = "fail" if any(v.severity == "error" for v in violations) else "pass"
    return StageResult(name=name, status=status, summary=summary, violations=violations, details=details or {})


class AdmissionPipeline:
    """Runs the admission stages for a repository checkout."""

    def __init__(self, ctx: AdmissionContext) -> None:
        self.ctx = ctx

    @classmethod
    def for_repo(
        cls,
        root: str | Path,
        *,
        manifest: Manifest | None = None,
        **kwargs,
    ) -> "AdmissionPipeline":
        root_path = Path(root).resolve()
        resolved = manifest or Manifest.find(root_path)
        ctx = AdmissionContext(root=root_path, manifest=resolved, **kwargs)
        return cls(ctx)

    # -- stages ------------------------------------------------------------
    def stage_manifest(self) -> StageResult:
        violations: list[Violation] = []
        toolchain_file = detect_toolchain(self.ctx.root)
        details = {"manifest": str(self.ctx.manifest.source_path), "toolchain_file": toolchain_file}
        if toolchain_file and toolchain_file != self.ctx.manifest.toolchain:
            violations.append(
                Violation(
                    rule="toolchain_mismatch",
                    category="conformance",
                    severity="error",
                    message=(
                        f"lean-toolchain pins {toolchain_file!r} but rosettalean.toml declares "
                        f"{self.ctx.manifest.toolchain!r}"
                    ),
                    remediation="Pin both to the same Lean release.",
                    file="lean-toolchain",
                    line=1,
                    column=0,
                    snippet=toolchain_file,
                )
            )
        return _stage("manifest", "manifest is valid" if not violations else "manifest inconsistent", violations, details=details)

    def _patches(self) -> list[FilePatch]:
        if self.ctx.diff_text is None:
            return []
        return parse_diff(self.ctx.diff_text)

    def stage_preflight(self) -> StageResult:
        patches = self._patches()
        if self.ctx.diff_text is not None:
            report = check_patches(patches, rule_set=self.ctx.rule_set, head_loader=self.ctx.head_loader)
            summary = f"scanned {len(report.files_scanned)} changed Lean file(s)"
        else:
            targets = list(self.ctx.changed_files)
            if not targets:
                root = self.ctx.root / self.ctx.manifest.theorems_root
                targets = [p.relative_to(self.ctx.root).as_posix() for p in sorted(root.rglob("*.lean"))] if root.is_dir() else []
            files: list[tuple[str, str]] = []
            for rel in targets:
                if not rel.endswith(".lean"):
                    continue
                text = self.ctx.head_loader(rel)
                if text is not None:
                    files.append((rel, text))
            report = check_files(files, rule_set=self.ctx.rule_set)
            summary = f"scanned {len(files)} Lean file(s)"
        if report.violations:
            summary = f"rejected {len(report.violations)} forbidden construct(s)"
        return _stage(
            "preflight",
            summary,
            report.violations,
            details={"files_scanned": report.files_scanned, "lines_scanned": report.lines_scanned},
        )

    def stage_path_policy(self) -> StageResult:
        if self.ctx.diff_text is None:
            return StageResult("path_policy", "skip", "no diff supplied (repository mode)", [])
        patches = self._patches()
        violations = protected_file_violations(
            patches,
            self.ctx.manifest.protected_files,
            author_is_maintainer=self.ctx.author_is_maintainer,
        )
        summary = "no protected path touched" if not violations else f"{len(violations)} protected path violation(s)"
        return _stage("path_policy", summary, violations, details={"author": self.ctx.author})

    def stage_pinning(self) -> StageResult:
        if self.ctx.diff_text is None or not self.ctx.base_rev:
            return StageResult("signature_pinning", "skip", "no base revision supplied", [])
        if not is_git_repo(self.ctx.root):
            return StageResult("signature_pinning", "skip", "not a git checkout", [])
        patches = self._patches()
        violations: list[Violation] = []
        checked = 0
        for patch in patches:
            if not patch.touched_paths or not any((p or "").endswith(".lean") for p in patch.touched_paths):
                continue
            old_path = patch.old_path
            new_path = patch.new_path
            base_source = ""
            head_source = ""
            if old_path and old_path.endswith(".lean") and patch.status != "added":
                base_source = self.ctx.base_loader(old_path) or ""
            if new_path and new_path.endswith(".lean") and patch.status not in ("deleted",):
                head_source = self.ctx.head_loader(new_path) or ""
            if not base_source and not head_source:
                continue
            checked += 1
            violations.extend(
                compare_signatures(
                    base_source,
                    head_source,
                    file=new_path or old_path or "<unknown>",
                )
            )
        # Detect deletions of Lean modules entirely.
        for patch in patches:
            if patch.status == "deleted" and not (patch.new_path or ""):
                continue
        summary = f"pinned {checked} changed Lean module(s)"
        if violations:
            summary = f"{len(violations)} statement pinning violation(s)"
        return _stage("signature_pinning", summary, violations)

    def _changed_lean_targets(self) -> list[str]:
        patches = self._patches()
        targets: list[str] = []
        for patch in patches:
            if patch.status == "deleted":
                continue
            for path in (patch.new_path,):
                if path and path.endswith(".lean") and path not in targets:
                    targets.append(path)
        if not targets and not (self.ctx.diff_text or "").strip():
            for rel in self.ctx.changed_files:
                if rel.endswith(".lean") and self.ctx.head_loader(rel) is not None:
                    targets.append(rel)
        return targets

    def stage_kernel(self) -> StageResult:
        if self.ctx.skip_compile:
            return StageResult("kernel_check", "skip", "compilation explicitly skipped", [])
        targets = self._changed_lean_targets()
        if not targets:
            return StageResult("kernel_check", "skip", "no changed Lean modules", [])
        try:
            compiler = self.ctx.compiler or select_compiler(
                prefer=self.ctx.compiler_preference, manifest=self.ctx.manifest
            )
        except SandboxUnavailable as exc:
            if self.ctx.strict:
                return StageResult(
                    "kernel_check",
                    "fail",
                    f"sandbox unavailable and strict mode requires it: {exc}",
                    [
                        Violation(
                            rule="sandbox_unavailable",
                            category="conformance",
                            severity="error",
                            message=str(exc),
                            remediation="Install docker and build the verifier image, or run with --allow-local-sandbox for local checks.",
                            file=targets[0],
                            line=0,
                            column=0,
                            snippet="",
                        )
                    ],
                    details={"targets": targets},
                )
            return StageResult("kernel_check", "skip", f"sandbox unavailable ({exc})", [], details={"targets": targets})
        if self.ctx.strict and not compiler.network_enforced:
            return StageResult(
                "kernel_check",
                "fail",
                "strict admission requires a network-denied sandbox; the local backend is not isolated",
                [
                    Violation(
                        rule="sandbox_not_isolated",
                        category="conformance",
                        severity="error",
                        message="local lake backend has no network isolation",
                        remediation="Use the Docker sandbox for admission; --allow-local-sandbox is for development only.",
                        file=targets[0],
                        line=0,
                        column=0,
                        snippet="",
                    )
                ],
                details={"targets": targets},
            )
        try:
            result = compiler.compile(self.ctx.root, targets)
        except SandboxUnavailable as exc:
            return StageResult("kernel_check", "skip", f"sandbox unavailable ({exc})", [], details={"targets": targets})
        violations: list[Violation] = []
        if not result.ok:
            first_line = ""
            if result.diagnostics:
                first_line = result.diagnostics[0].message
            violations.append(
                Violation(
                    rule="kernel_check_failed",
                    category="conformance",
                    severity="error",
                    message=f"kernel check failed: {first_line or result.stderr[:400]}",
                    remediation="Fix the Lean diagnostics reported in the stage details.",
                    file=targets[0],
                    line=0,
                    column=0,
                    snippet="",
                )
            )
        summary = "kernel check passed" if result.ok else "kernel check failed"
        return _stage(
            "kernel_check",
            summary,
            violations,
            details={
                "targets": targets,
                "backend": result.backend,
                "network_enforced": result.network_enforced,
                "duration_s": round(result.duration_s, 2),
                "timed_out": result.timed_out,
                "diagnostics": [d.to_dict() for d in result.diagnostics[:40]],
                "commands": result.commands,
            },
        )

    def stage_pairs(self) -> StageResult:
        if self.ctx.diff_text is not None:
            report = check_pr(
                self._patches(),
                loader=self.ctx.head_loader,
                manifest=self.ctx.manifest,
                base_loader=self.ctx.base_loader if self.ctx.base_rev else None,
            )
            summary = f"checked {report.pairs_checked} pair(s) in diff"
        else:
            report = check_repository(self.ctx.root, self.ctx.manifest)
            summary = f"checked {report.pairs_checked} pair(s) repository-wide"
        if report.violations:
            summary = f"{len(report.violations)} pair conformance violation(s)"
        return _stage("pair_conformance", summary, report.violations)

    def stage_attribution(self) -> StageResult:
        if self.ctx.attribution_check is None:
            return StageResult("attribution", "skip", "no attribution checker supplied", [])
        try:
            violations = self.ctx.attribution_check()
        except Exception as exc:  # noqa: BLE001 - attribution failure must not crash admission
            violations = [
                Violation(
                    rule="attribution_error",
                    category="attribution",
                    severity="error",
                    message=f"attribution engine failed: {exc}",
                    remediation="Regenerate the contributor block and the DAG artifact.",
                    file="rosettalean.toml",
                    line=1,
                    column=0,
                    snippet="",
                )
            ]
        summary = "contributor block is current" if not violations else f"{len(violations)} attribution violation(s)"
        return _stage("attribution", summary, violations)

    def run(self) -> AdmissionReport:
        if self.ctx.diff_text is None and self.ctx.base_rev and is_git_repo(self.ctx.root):
            self.ctx.diff_text = ""
        head = rev_parse(self.ctx.root, "HEAD") if is_git_repo(self.ctx.root) else None
        report = AdmissionReport(
            base_rev=self.ctx.base_rev,
            head_rev=head,
            toolchain=detect_toolchain(self.ctx.root),
            strict=self.ctx.strict,
        )
        report.stages.append(self._guard(self.stage_manifest))
        report.stages.append(self._guard(self.stage_preflight))
        report.stages.append(self._guard(self.stage_path_policy))
        report.stages.append(self._guard(self.stage_pinning))
        report.stages.append(self._guard(self.stage_kernel))
        report.stages.append(self._guard(self.stage_pairs))
        report.stages.append(self._guard(self.stage_attribution))
        return report

    @staticmethod
    def _guard(stage_fn: Callable[[], StageResult]) -> StageResult:
        name = getattr(stage_fn, "__name__", "stage").replace("stage_", "")
        try:
            return stage_fn()
        except Exception as exc:  # noqa: BLE001 - a stage crash is a rejection, not a hang
            return StageResult(
                name=name,
                status="fail",
                summary=f"stage crashed: {exc}",
                violations=[
                    Violation(
                        rule="stage_crash",
                        category="conformance",
                        severity="error",
                        message=f"{name} crashed: {type(exc).__name__}: {exc}",
                        remediation="This is a tooling failure; inspect the stack trace in the Action log.",
                        file="<stage>",
                        line=0,
                        column=0,
                        snippet="",
                    )
                ],
            )


def run_admission(
    root: str | Path,
    *,
    manifest_path: str | Path | None = None,
    diff_text: str | None = None,
    base_rev: str | None = None,
    changed_files: Sequence[str] | None = None,
    author: str | None = None,
    author_is_maintainer: bool = False,
    strict: bool = True,
    compiler_preference: str = "auto",
    skip_compile: bool = False,
    all_pairs: bool = False,
    rule_set: RuleSet | None = None,
    attribution_check: ViolationHook | None = None,
    compiler: Compiler | None = None,
) -> AdmissionReport:
    """Convenience entry point used by the CLI, the Action and the worker."""
    manifest = Manifest.load(manifest_path) if manifest_path else Manifest.find(root)
    pipeline = AdmissionPipeline.for_repo(
        root,
        manifest=manifest,
        diff_text=diff_text,
        base_rev=base_rev,
        changed_files=list(changed_files or []),
        author=author,
        author_is_maintainer=author_is_maintainer,
        strict=strict,
        compiler_preference=compiler_preference,
        skip_compile=skip_compile,
        all_pairs=all_pairs,
        rule_set=rule_set or RuleSet(),
        attribution_check=attribution_check,
        compiler=compiler,
    )
    return pipeline.run()


__all__ = [
    "AdmissionContext",
    "AdmissionPipeline",
    "AdmissionReport",
    "StageResult",
    "run_admission",
]
