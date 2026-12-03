"""The edge worker pipeline: claim -> generate -> verify -> publish.

Everything the worker does is local until the very last step:

1. claim the issue with the /claim protocol and wait until the lock is confirmed;
2. clone the upstream repository anonymously;
3. generate the proof with the translator pipeline (retrieval + repair loop);
4. commit locally and extract the Proof DAG, then score attribution from git blame;
5. render the paired narrative and assemble the Markdown document;
6. run the full admission pipeline locally (preflight, pinning, kernel, pairs);
7. only then publish through the Git Data API as one commit (Contents API
   fallback) and open the PR.

A failure at any step releases the claim and reports why, so the issue never
stays locked by a worker that gave up.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from rosettalean_meta.attribution import Authorship, authorship_from_git
from rosettalean_meta.dag import canonical_dag_hash
from rosettalean_meta.driver import extract_artifacts
from rosettalean_meta.report import render_pr_preview
from rosettalean_meta.scoring import AttributionConfig, AttributionResult, score_dag
from rosettalean_translator.formalize import FormalizationRequest, FormalizationResult, RepoCompiler
from rosettalean_translator.informalize import InformalizationRequest
from rosettalean_translator.pipeline import TranslationPipeline
from rosettalean_translator.rag import MathlibIndex, build_corpus_from_lean_files, discover_lean_files
from rosettalean_translator.trajectory import summarize_trajectory
from rosettalean_verifier.admission import run_admission
from rosettalean_verifier.frontmatter import parse_yaml
from rosettalean_verifier.manifest import Manifest
from rosettalean_verifier.schema import check_schema, validate as validate_schema
from rosettalean_verifier.signature import parse_declarations

from .claims import ClaimCoordinator, ClaimGranted
from .config import ConfigError, WorkerConfig
from .github import GitHubClient, GitHubError, Issue
from .repotools import GitError, GitRepo

META_START = "<!-- rosettalean:meta"
META_END = "-->"
BT = chr(96)
FENCE = BT * 3


def code(text: Any) -> str:
    return BT + str(text) + BT


class WorkerFailure(RuntimeError):
    """A task-level failure that should be reported to the issue."""


class IssueMetadataError(WorkerFailure):
    """The issue does not carry valid rosettalean metadata."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def issue_schema() -> dict[str, Any]:
    from rosettalean_verifier.manifest import schema_path

    path = schema_path().parent / "issue-meta.schema.json"
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    check_schema(data)
    return data


ISSUE_FORM_HEADINGS = {
    "theorem id": "theorem_id",
    "theorem_id": "theorem_id",
    "lean declaration name": "lean_name",
    "lean declaration": "lean_name",
    "lean name": "lean_name",
    "lean_name": "lean_name",
    "paired lean file": "lean_file",
    "paired file": "lean_file",
    "lean file": "lean_file",
    "lean_file": "lean_file",
    "natural-language statement": "statement",
    "natural language statement": "statement",
    "statement": "statement",
    "target theorem name": "lean_name",
    "target theorem": "lean_name",
    "target theorem statement": "statement",
    "proposed theorem statement": "statement",
    "proposed statement": "statement",
    "source reference": "source_ref",
    "human source": "source_ref",
    "source_ref": "source_ref",
    "source": "source_ref",
    "dependencies": "dependencies",
    "domain": "domain",
}


def _clean_form_value(value: str) -> str:
    text = value.strip()
    if text in ("_No response_", "No response", "None"):
        return ""
    if len(text) >= 2 and text.startswith(BT) and text.endswith(BT) and "\n" not in text:
        text = text[1:-1].strip()
    return text


def _parse_issue_form(body: str) -> dict[str, Any]:
    """Parse the standard Markdown a GitHub Issue Form renders: '### Field' blocks."""
    fields: dict[str, str] = {}
    heading: str | None = None
    buffer: list[str] = []
    for line in body.splitlines():
        if line.startswith("### "):
            if heading is not None:
                fields[heading] = "\n".join(buffer).strip()
            heading = line[4:].strip()
            buffer = []
            continue
        if heading is not None:
            buffer.append(line)
    if heading is not None:
        fields[heading] = "\n".join(buffer).strip()

    metadata: dict[str, Any] = {}
    for heading_name, raw_value in fields.items():
        key = ISSUE_FORM_HEADINGS.get(heading_name.casefold().strip())
        if key is None:
            continue
        value = _clean_form_value(raw_value)
        if not value:
            continue
        if key == "dependencies":
            items = [item.strip(" -*") for item in value.splitlines() if item.strip(" -*")]
            metadata[key] = [item for item in items if item]
        else:
            metadata[key] = value
    return metadata


def parse_issue_metadata(body: str) -> dict[str, Any]:
    """Extract and validate task metadata from an issue body.

    Supports both transports described by the protocol:

    * the machine-readable `<!-- rosettalean:meta -->` YAML block, and
    * the standard GitHub Issue Form Markdown (`### Field` followed by the value),
      so humans creating an issue through the web template produce a task the
      worker can pick up (red-team P1-06).
    """
    start = body.find(META_START)
    if start >= 0:
        inner_start = body.find("\n", start)
        end = body.find(META_END, inner_start if inner_start >= 0 else start)
        if inner_start < 0 or end < 0:
            raise IssueMetadataError("issue metadata block is not terminated")
        raw = body[inner_start:end]
        try:
            parsed = parse_yaml(raw)
        except Exception as exc:  # noqa: BLE001 - YAML errors are user input
            raise IssueMetadataError(f"issue metadata is not valid YAML: {exc}") from exc
        if not isinstance(parsed, dict):
            raise IssueMetadataError("issue metadata must be a YAML mapping")
        metadata = {str(key): value for key, value in parsed.items()}
    else:
        metadata = _parse_issue_form(body)
        if not metadata:
            raise IssueMetadataError(
                "issue body has neither a rosettalean:meta block nor a GitHub Issue Form layout"
            )
    errors = validate_schema(metadata, issue_schema())
    if errors:
        raise IssueMetadataError("issue metadata failed validation: " + "; ".join(errors))
    return metadata


def infer_lean_name(lean_source: str) -> str | None:
    """Pick the declaration that still carries a placeholder proof."""
    declarations = parse_declarations(lean_source)
    lines = lean_source.splitlines()
    if not declarations:
        return None
    for decl in declarations:
        start = max(1, decl.line)
        end = max(start, min(decl.end_line, len(lines)))
        body = "\n".join(lines[start - 1 : end])
        if "sorry" in body:
            return decl.name
    if len(declarations) == 1:
        return declarations[0].name
    return None


@dataclass
class RunResult:
    issue: int
    status: str  # pr_opened | claim_lost | claim_timeout | failed | skipped | dry_run
    message: str
    pr_number: int | None = None
    branch: str | None = None
    trajectory_hash: str | None = None
    dag_hash: str | None = None
    contributors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in ("pr_opened", "dry_run")

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue": self.issue,
            "status": self.status,
            "message": self.message,
            "pr_number": self.pr_number,
            "branch": self.branch,
            "trajectory_hash": self.trajectory_hash,
            "dag_hash": self.dag_hash,
            "contributors": list(self.contributors),
            "warnings": list(self.warnings),
        }


class WorkerRunner:
    """Orchestrates one worker over one or more issues."""

    def __init__(
        self,
        config: WorkerConfig,
        *,
        client: GitHubClient | None = None,
        pipeline: TranslationPipeline | None = None,
        compiler: Any | None = None,
        verifier_compiler: Any | None = None,
        git_bin: str = "git",
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        workspace_root: str | Path | None = None,
        extractor_backend: str | None = None,
        comment_on_failure: bool | None = None,
    ) -> None:
        self.config = config
        self._client = client
        self._pipeline = pipeline
        self._compiler = compiler
        self._verifier_compiler = verifier_compiler
        self.git_bin = git_bin
        self._sleep = sleep
        self._now = now
        self.workspace_root = Path(workspace_root) if workspace_root else None
        self.extractor_backend = extractor_backend or config.worker.extractor_backend
        self.comment_on_failure = (
            config.worker.comment_on_failure if comment_on_failure is None else comment_on_failure
        )
        self.fork_poll_attempts = 10
        self.fork_poll_interval_seconds = 2.0
        self.publish_strategy = "auto"

    # -- lazy dependencies -------------------------------------------------
    @property
    def client(self) -> GitHubClient:
        if self._client is None:
            self._client = GitHubClient(self.config.github)
        return self._client

    def _resolve_login(self) -> str:
        login = self.config.github.login
        if not login:
            login = self.client.get_authenticated_login()
            self.config.github.login = login
        if not self.config.github.fork_owner:
            self.config.github.fork_owner = login
        return login

    def _build_pipeline(self) -> TranslationPipeline:
        from rosettalean_translator.providers import RouterConfig

        settings = self.config.translator
        if not settings.execution_model:
            raise ConfigError("translator.execution_model is required to run the worker")
        router_config = RouterConfig(
            base_url=settings.base_url,
            reasoning_model=settings.reasoning_model or settings.execution_model,
            execution_model=settings.execution_model,
            api_key=settings.api_key,
            temperature=settings.temperature,
            max_tokens=settings.max_tokens,
            timeout=settings.timeout,
        )
        index = MathlibIndex([])
        if settings.index_path:
            index_path = Path(settings.index_path).expanduser()
            if index_path.is_file():
                index = MathlibIndex.from_jsonl(index_path)
        return TranslationPipeline.from_config(
            router_config,
            index,
            compiler=None,
            max_repair_rounds=self.config.worker.max_repair_rounds,
        )

    @property
    def pipeline(self) -> TranslationPipeline:
        if self._pipeline is None:
            self._pipeline = self._build_pipeline()
        return self._pipeline

    def _resolve_verifier_compiler(self, manifest: Manifest | None = None) -> Any | None:
        if self._verifier_compiler is not None:
            return self._verifier_compiler
        try:
            from rosettalean_verifier.sandbox import select_compiler

            self._verifier_compiler = select_compiler(
                prefer=self.config.worker.verifier_backend, manifest=manifest
            )
        except Exception:  # noqa: BLE001 - absence of a local toolchain is a reportable condition
            self._verifier_compiler = None
        return self._verifier_compiler

    # -- issue selection ---------------------------------------------------
    def select_issues(self, *, limit: int = 10) -> list[Issue]:
        issues = self.client.list_open_issues(
            self.config.repository.owner,
            self.config.repository.name,
            labels=["status:open"],
            exclude_labels=["claimed"],
            limit=limit * 4,
        )
        selected: list[Issue] = []
        for issue in issues:
            try:
                parse_issue_metadata(issue.body)
            except IssueMetadataError:
                continue
            selected.append(issue)
            if len(selected) >= limit:
                break
        return selected

    # -- public API --------------------------------------------------------
    def run(
        self,
        *,
        only_issue: int | None = None,
        max_issues: int = 1,
        loop: bool = False,
        dry_run: bool = False,
    ) -> list[RunResult]:
        results: list[RunResult] = []
        while len(results) < max(1, max_issues):
            if only_issue is not None:
                numbers = [only_issue]
            else:
                issues = self.select_issues(limit=max(1, max_issues) + len(results))
                numbers = [issue.number for issue in issues if issue.number not in {r.issue for r in results}]
            if not numbers:
                break
            for number in numbers:
                result = self.run_issue(number, dry_run=dry_run)
                results.append(result)
                if result.status in ("pr_opened", "dry_run"):
                    break
                if only_issue is not None:
                    break
            if not loop or only_issue is not None:
                break
        return results

    def run_issue(self, number: int, *, dry_run: bool = False) -> RunResult:
        login = self._resolve_login()
        try:
            issue = self.client.get_issue(self.config.repository.owner, self.config.repository.name, number)
        except GitHubError as exc:
            return RunResult(issue=number, status="failed", message=f"cannot read issue #{number}: {exc}")
        coordinator = ClaimCoordinator(
            self.client,
            owner=self.config.repository.owner,
            repo=self.config.repository.name,
            login=login,
            claim_label="claimed",
            poll_interval_seconds=self.config.worker.poll_interval_seconds,
            poll_timeout_seconds=self.config.worker.poll_timeout_seconds,
            claim_timeout_hours=2.0,
            sleep=self._sleep,
            now=self._now,
        )
        claim = coordinator.claim(number)
        if not isinstance(claim, ClaimGranted):
            status = "claim_lost" if claim.__class__.__name__ == "ClaimLost" else "claim_timeout"
            detail = getattr(claim, "reason", "claim was not confirmed")
            competitor = getattr(claim, "competitor", "")
            message = f"{detail} (competitor: {competitor})" if competitor else detail
            return RunResult(issue=number, status=status, message=message)

        if self.workspace_root is not None:
            self.workspace_root.mkdir(parents=True, exist_ok=True)
            workspace = Path(
                tempfile.mkdtemp(prefix=f"rosettalean-{number}-", dir=str(self.workspace_root))
            )
        else:
            workspace = Path(tempfile.mkdtemp(prefix=f"rosettalean-{number}-"))
        try:
            return self._execute(issue, claim, workspace, dry_run=dry_run, login=login)
        except WorkerFailure as exc:
            self._report_failure(number, str(exc))
            return RunResult(issue=number, status="failed", message=str(exc))
        except (GitHubError, GitError, ConfigError) as exc:
            self._report_failure(number, f"worker infrastructure error: {exc}")
            return RunResult(issue=number, status="failed", message=str(exc))
        finally:
            shutil.rmtree(workspace, ignore_errors=True)

    # -- internals ---------------------------------------------------------
    def _release_comment(self, issue_number: int, reason: str) -> None:
        if not self.comment_on_failure:
            return
        login = self.config.github.login
        coordinator = ClaimCoordinator(
            self.client, owner=self.config.repository.owner, repo=self.config.repository.name, login=login
        )
        try:
            self.client.create_comment(
                self.config.repository.owner,
                self.config.repository.name,
                issue_number,
                "RosettaLean worker could not complete this task.\n\n"
                f"Reason: {reason[:3000]}\n\n"
                "The claim is being released so another worker can pick it up.",
            )
            coordinator.release(issue_number)
        except GitHubError:
            return

    def _report_failure(self, issue_number: int, reason: str) -> None:
        self._release_comment(issue_number, reason)

    def _execute(
        self,
        issue: Issue,
        claim: ClaimGranted,
        workspace: Path,
        *,
        dry_run: bool,
        login: str,
    ) -> RunResult:
        repository = self.config.repository
        metadata = parse_issue_metadata(issue.body)
        lean_file = str(metadata["lean_file"]).replace("\\", "/").strip("/")
        statement = str(metadata["statement"])
        source_ref = str(metadata.get("source_ref", ""))
        theorem_id = str(metadata["theorem_id"])
        default_branch = repository.default_branch

        repo = GitRepo.clone(
            repository.resolved_clone_url(),
            workspace / "repo",
            git_bin=self.git_bin,
        )
        base_rev = repo.current_rev()
        branch = f"rosettalean/issue-{issue.number}-{claim.worker_id[:6]}"
        repo.create_branch(branch)

        manifest = Manifest.load(repo.path / "rosettalean.toml")
        if not repo.exists(lean_file):
            raise WorkerFailure(f"target Lean file {lean_file!r} is not present at {default_branch}")
        context_source = repo.read_file(lean_file)
        lean_name = str(metadata.get("lean_name") or "") or infer_lean_name(context_source)
        if not lean_name:
            raise WorkerFailure(
                "cannot determine which declaration to formalise; add lean_name to the issue metadata"
            )
        if "sorry" not in context_source:
            raise WorkerFailure(f"{lean_file!r} does not contain a placeholder proof; nothing to formalise")

        trajectories_root = manifest.trajectory_root
        dag_root = manifest.dag_root
        parts = lean_file.split("/")
        domain = parts[-2] if len(parts) >= 3 else "general"
        stem = Path(lean_file).stem
        trajectory_path = repo.path / trajectories_root / domain / (stem + ".jsonl")
        trajectory_path.parent.mkdir(parents=True, exist_ok=True)

        pipeline = self.pipeline
        verifier_compiler = self._resolve_verifier_compiler(manifest)
        candidate_compiler = self._compiler
        if candidate_compiler is None and verifier_compiler is not None:
            candidate_compiler = RepoCompiler(repo.path, verifier_compiler)
        pipeline.compiler = candidate_compiler
        pipeline.trajectory_dir = trajectory_path.parent
        pipeline.repo_index = MathlibIndex(
            build_corpus_from_lean_files(
                discover_lean_files(repo.path, subdir=manifest.theorems_root),
                root=repo.path,
            ),
            source="repository",
        )

        request = FormalizationRequest(
            theorem_id=theorem_id,
            lean_name=lean_name,
            nl_statement=statement,
            lean_file=lean_file,
            context_source=context_source,
            source_ref=source_ref,
            title=issue.title,
            issue=issue.number,
        )
        formalization: FormalizationResult = pipeline.formalize(request, trajectory_path=trajectory_path)
        if not formalization.ok:
            problems = formalization.error or ""
            if not problems and formalization.checks:
                problems = "; ".join(formalization.checks[-1].problems)
            raise WorkerFailure("formalisation failed: " + (problems or "unknown error"))
        if not formalization.verified:
            raise WorkerFailure(
                "the proof was not kernel-checked locally; refusing to open a PR. "
                "Install the pinned Lean toolchain (lake) or docker."
            )

        repo.write_file(lean_file, formalization.lean_source)
        repo.add_all()
        repo.commit(
            f"rosettalean: prove {theorem_id} (worker {claim.worker_id})",
            author_name=self._identity_name(login),
            author_email=self._identity_email(login),
        )

        from rosettalean_verifier.sandbox import DockerSandbox

        extraction_sandbox = (
            verifier_compiler
            if verifier_compiler is not None
            and isinstance(verifier_compiler, DockerSandbox)
            and verifier_compiler.network_enforced
            else None
        )
        extraction = extract_artifacts(
            root=repo.path,
            lean_file=lean_file,
            lean_name=lean_name,
            backend=self.extractor_backend,
            theorems_root=manifest.theorems_root,
            toolchain=manifest.toolchain,
            sandbox=extraction_sandbox,
        )
        dag = extraction.dag
        dag_hash = canonical_dag_hash(dag)
        dag_path = repo.path / dag_root / domain / (stem + ".json")
        dag_path.parent.mkdir(parents=True, exist_ok=True)
        dag_path.write_text(json.dumps(dag, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        authorship = authorship_from_git(
            repo.path,
            dag,
            rev="HEAD",
            theorems_root=manifest.theorems_root,
        )
        warnings: list[str] = list(authorship.warnings)
        self._supplement_authorship(authorship, dag, login, warnings)
        attribution_config = AttributionConfig.from_manifest(manifest)
        attribution: AttributionResult = score_dag(
            dag,
            authorship.by_node,
            joint_attribution=manifest.joint_attribution,
            config=attribution_config,
        )

        narrative = pipeline.informalize(
            InformalizationRequest(
                theorem_id=theorem_id,
                lean_name=lean_name,
                lean_source=formalization.lean_source,
                nl_statement=statement,
                title=issue.title,
                source_ref=source_ref,
                dag=dag,
                proof_tree=extraction.proof_tree,
                contributors=attribution.frontmatter_contributors(attribution_config.round_decimals),
                joint_attribution=manifest.joint_attribution,
                trajectory_hash=formalization.trajectory_hash,
                dag_hash=dag_hash,
            )
        )
        pair = pipeline.build_pair(
            theorem_id=theorem_id,
            lean_file=lean_file,
            source_ref=source_ref,
            dag=dag,
            narrative=narrative,
            contributors=attribution.frontmatter_contributors(attribution_config.round_decimals),
            joint_attribution=manifest.joint_attribution,
            formalization=formalization,
            title=issue.title,
            status="verified",
            trajectory_hash=formalization.trajectory_hash,
            dag_hash=dag_hash,
            round_decimals=attribution_config.round_decimals,
        )
        doc_path = lean_file[: -len(".lean")] + ".md"
        repo.write_file(doc_path, pair.render())
        repo.add_all()
        repo.commit(
            f"rosettalean: paired narrative + Proof DAG for {theorem_id}",
            author_name=self._identity_name(login),
            author_email=self._identity_email(login),
        )

        diff_text = repo.diff(base_rev)
        changed = repo.changed_files(base_rev)
        from rosettalean_verifier.sandbox import DockerSandbox

        require_semantic_types = verifier_compiler is not None and isinstance(
            verifier_compiler, DockerSandbox
        )
        report = run_admission(
            repo.path,
            manifest_path=repo.path / "rosettalean.toml",
            diff_text=diff_text,
            base_rev=base_rev,
            changed_files=changed,
            author=login,
            author_is_maintainer=manifest.is_maintainer(login),
            strict=False,
            compiler_preference=self.config.worker.verifier_backend,
            compiler=verifier_compiler,
            require_kernel_types=require_semantic_types,
        )
        if not report.ok:
            details = "; ".join(
                f"{stage.name}: {stage.summary}" for stage in report.stages if stage.status == "fail"
            )
            raise WorkerFailure("local admission rejected the change: " + details)

        if dry_run:
            return RunResult(
                issue=issue.number,
                status="dry_run",
                message=f"change verified locally at {branch} ({len(changed)} file(s))",
                branch=branch,
                trajectory_hash=formalization.trajectory_hash,
                dag_hash=dag_hash,
                contributors=attribution.frontmatter_contributors(),
                warnings=warnings,
            )

        files = [
            lean_file,
            doc_path,
            trajectory_path.relative_to(repo.path).as_posix(),
            dag_path.relative_to(repo.path).as_posix(),
        ]
        pr_number = self._publish(
            issue=issue,
            repo=repo,
            branch=branch,
            base_branch=default_branch,
            files=files,
            attribution=attribution,
            dag=dag,
            trajectory_path=trajectory_path,
            login=login,
            theorem_id=theorem_id,
        )
        return RunResult(
            issue=issue.number,
            status="pr_opened",
            message=f"opened PR #{pr_number}",
            pr_number=pr_number,
            branch=branch,
            trajectory_hash=formalization.trajectory_hash,
            dag_hash=dag_hash,
            contributors=attribution.frontmatter_contributors(),
            warnings=warnings,
        )

    def _identity_name(self, login: str) -> str:
        return self.config.identity.name or login

    def _identity_email(self, login: str) -> str:
        if self.config.identity.email:
            return self.config.identity.email
        return f"{login}@users.noreply.github.com"

    def _supplement_authorship(
        self,
        authorship: Authorship,
        dag: dict[str, Any],
        login: str,
        warnings: list[str],
    ) -> None:
        """Credit declarations whose blame lines are not reachable (new files)."""
        author_id = self._identity_email(login).casefold()
        for node in dag.get("nodes", []):
            if node.get("layer") != "project":
                continue
            node_id = str(node["id"])
            if authorship.by_node.get(node_id):
                continue
            entry = {
                "id": author_id,
                "name": self._identity_name(login),
                "email": self._identity_email(login),
                "handle": login,
            }
            authorship.authors[author_id] = entry
            authorship.by_node[node_id] = [{**entry, "share": 1.0}]
            warnings.append(f"declaration {node_id!r} had no git blame; credited to the worker identity")

    def _publish(
        self,
        *,
        issue: Issue,
        repo: GitRepo,
        branch: str,
        base_branch: str,
        files: list[str],
        attribution: AttributionResult,
        dag: dict[str, Any],
        trajectory_path: Path,
        login: str,
        theorem_id: str,
    ) -> int:
        owner = self.config.repository.owner
        name = self.config.repository.name
        fork_owner = self.config.github.fork_owner or login
        self._ensure_fork(fork_owner)
        base_sha = self.client.get_branch_sha(owner, name, base_branch)

        pushed_with_git_data = False
        if self.publish_strategy in ("auto", "git-data"):
            try:
                self._publish_git_data(
                    fork_owner=fork_owner,
                    name=name,
                    branch=branch,
                    base_sha=base_sha,
                    repo=repo,
                    files=files,
                    message=f"rosettalean: prove {theorem_id} (worker {login})",
                    login=login,
                )
                pushed_with_git_data = True
            except GitHubError:
                pushed_with_git_data = False
        if not pushed_with_git_data:
            self._publish_contents(
                fork_owner=fork_owner,
                name=name,
                base_branch=base_branch,
                branch=branch,
                base_sha=base_sha,
                repo=repo,
                files=files,
                theorem_id=theorem_id,
                login=login,
            )
        trajectory_summary = summarize_trajectory(trajectory_path)
        preview = render_pr_preview(head=attribution, head_dag=dag)
        body = (
            f"Closes #{issue.number}\n\n"
            "## RosettaLean formalisation\n\n"
            f"* theorem: {code(theorem_id)}\n"
            f"* worker: @{login}\n"
            f"* trajectory: {code(trajectory_summary.sha256)}\n"
            f"* proof DAG: {code(canonical_dag_hash(dag))}\n"
            f"* extractor backend: {code(dag.get('generator', {}).get('backend', 'unknown'))}\n\n"
            "### Verification performed locally\n\n"
            "* static preflight (no sorry/axiom/#eval/IO/elaborator constructs)\n"
            "* theorem signature unchanged versus the base commit\n"
            "* kernel check via lake env lean\n"
            "* paired narrative and frontmatter conformance\n\n"
            "### Trajectory summary\n\n"
            + FENCE
            + "json\n"
            + json.dumps(trajectory_summary.to_dict(), indent=2, ensure_ascii=False)
            + "\n"
            + FENCE
            + "\n\n"
            + preview
        )
        title = f"rosettalean: formalize {theorem_id}"
        created = self.client.create_pull_request(
            owner,
            name,
            title=title,
            head=f"{fork_owner}:{branch}",
            base=base_branch,
            body=body,
        )
        pr_number = int(created.get("number", 0))
        ClaimCoordinator(self.client, owner=owner, repo=name, login=login).announce_done(
            issue.number,
            pr_number,
            f"Formalisation verified and PR opened: {trajectory_summary.sha256}",
        )
        return pr_number


    def _ensure_fork(self, fork_owner: str) -> None:
        """Create the fork and wait for GitHub's asynchronous fork job.

        The fork endpoint answers 202 before the repository exists, so the old code
        could race it and fail on the first API call against the fork. We poll the
        fork repository until it is readable (P2).
        """
        owner = self.config.repository.owner
        name = self.config.repository.name
        try:
            self.client.create_fork(owner, name)
        except GitHubError as exc:
            if exc.status not in (422, 403, 409):
                raise
        last_error: GitHubError | None = None
        for _ in range(max(1, int(self.fork_poll_attempts))):
            try:
                self.client.get_repository(fork_owner, name)
                return
            except GitHubError as exc:
                last_error = exc
                self._sleep(self.fork_poll_interval_seconds)
        raise GitHubError(f"fork {fork_owner}/{name} did not become available: {last_error}")

    def _publish_git_data(
        self,
        *,
        fork_owner: str,
        name: str,
        branch: str,
        base_sha: str,
        repo: GitRepo,
        files: list[str],
        message: str,
        login: str,
    ) -> None:
        """Publish all files as one commit through the Git Data API.

        Contents-API publishing writes one commit per file, which makes review and
        reverts noisy; the Git Data API builds blobs -> tree -> commit in one
        operation (P2: "single commit PR").
        """
        base_commit = self.client.get_git_commit(fork_owner, name, base_sha)
        tree_info = base_commit.get("tree") or {}
        base_tree = str(tree_info.get("sha") or "")
        entries = []
        for path in files:
            content = (repo.path / path).read_text(encoding="utf-8")
            blob_sha = self.client.create_git_blob(fork_owner, name, content)
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob_sha})
        tree_sha = self.client.create_git_tree(fork_owner, name, entries, base_tree=base_tree or None)
        commit = self.client.create_git_commit(
            fork_owner,
            name,
            message,
            tree_sha,
            [base_sha],
            author_name=self._identity_name(login),
            author_email=self._identity_email(login),
        )
        commit_sha = str(commit.get("sha", ""))
        if not commit_sha:
            raise GitHubError("git commit creation returned no sha")
        ref = f"refs/heads/{branch}"
        try:
            self.client.create_git_ref(fork_owner, name, ref, commit_sha)
        except GitHubError as exc:
            if exc.status not in (422,):
                raise
            self.client.update_git_ref(fork_owner, name, ref, commit_sha, force=True)

    def _publish_contents(
        self,
        *,
        fork_owner: str,
        name: str,
        base_branch: str,
        branch: str,
        base_sha: str,
        repo: GitRepo,
        files: list[str],
        theorem_id: str,
        login: str,
    ) -> None:
        """Fallback publishing: one Contents-API commit per file."""
        try:
            self.client.create_branch(fork_owner, name, branch, base_sha)
        except GitHubError as exc:
            if exc.status not in (422,):
                raise
        for path in files:
            content = (repo.path / path).read_text(encoding="utf-8")
            existing = self.client.get_file(fork_owner, name, path, ref=base_branch)
            self.client.put_file(
                fork_owner,
                name,
                path,
                content,
                f"rosettalean: update {path} for {theorem_id}",
                branch,
                sha=existing.sha if existing else None,
                author_name=self._identity_name(login),
                author_email=self._identity_email(login),
            )


__all__ = [
    "IssueMetadataError",
    "RunResult",
    "WorkerFailure",
    "WorkerRunner",
    "infer_lean_name",
    "parse_issue_metadata",
    "utc_now",
]
