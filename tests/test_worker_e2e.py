"""End-to-end worker run: claim -> generate -> verify -> publish, against a mock GitHub."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytest

from rosettalean_meta.attribution import authorship_from_git
from rosettalean_translator.formalize import ScriptedCompiler
from rosettalean_translator.pipeline import TranslationPipeline
from rosettalean_translator.providers import MockProvider, ProviderRouter
from rosettalean_translator.rag import MathlibIndex
from rosettalean_worker.config import (
    GitHubConfig,
    IdentitySettings,
    RepositoryConfig,
    TranslatorSettings,
    WorkerConfig,
    WorkerSettings,
)
from rosettalean_worker.github import GitHubClient
from rosettalean_worker.runner import WorkerRunner

from helpers import (
    LEAN_MODULE,
    LEAN_MODULE_PROVED,
    clone_bare,
    commit_all,
    init_git_repo,
    issue_body,
    manifest_text,
    write_repo,
)
from mock_github import MockGitHub

BT = chr(96)
FENCE = BT * 3
PLAN = "Plan: instantiate Nat.exists_infinite_primes at n and extract the witness."
THEOREM_ID = "openpolymath.number_theory.primes"
QUALIFIED = "OpenPolymath.NumberTheory.exists_prime_gt"
LEAN_PATH = "theorems/number_theory/primes.lean"
DOC_PATH = "theorems/number_theory/primes.md"

BASE_DOC = """---
schema_version: "1.0"
id: openpolymath.number_theory.primes
lean_file: theorems/number_theory/primes.lean
status: open_sorry
source_ref: "Euclid, Elements IX.20"
dependencies: []
contributors:
  - name: "OpenPolymath Bot"
    handle: openpolymath-bot
    score: 0.1
joint_attribution: "The OpenPolymath Collaboration"
trajectory_hash: ""
dag_hash: ""
---

# Infinitely many primes

Placeholder narrative pending the proof.
"""


def fenced(source: str) -> str:
    return "Here is the file.\n\n" + FENCE + "lean\n" + source + "\n" + FENCE + "\n"


class FakeVerifierCompiler:
    """A verifier backend stand-in: reports success without a Lean toolchain."""

    network_enforced = False
    backend = "fake-verifier"

    def available(self) -> bool:
        return True

    def compile(self, repo_root, files, *, timeout=None, axiom_targets=None):
        from rosettalean_verifier.sandbox import CompileResult

        audit = [
            {"file": path, "declaration": declaration, "axioms": [], "ok": True, "raw": "does not depend on any axioms"}
            for path, declarations in (axiom_targets or {}).items()
            for declaration in declarations
        ]
        return CompileResult(
            ok=True,
            exit_code=0,
            stdout="",
            stderr="",
            duration_s=0.01,
            diagnostics=[],
            backend=self.backend,
            network_enforced=self.network_enforced,
            axiom_audit=audit,
        )


@dataclass
class World:
    server: MockGitHub
    upstream: Path
    clone_url: str


def make_world(tmp_path: Path, *, login: str = "alice", token: str = "alice-token", issue: int = 1) -> World:
    upstream = write_repo(
        tmp_path / "upstream",
        {
            LEAN_PATH: LEAN_MODULE,
            DOC_PATH: BASE_DOC,
            "lakefile.toml": 'name = "openpolymath"\n',
            "lake-manifest.json": "{}\n",
        },
        manifest=manifest_text(maintainers=["alice"]),
    )
    init_git_repo(upstream)
    commit_all(upstream, "initial")
    clone_url = clone_bare(upstream, tmp_path / "upstream.git")
    server = MockGitHub(
        owner="OpenPolymath",
        repo="openpolymath",
        login=login,
        token=token,
        clone_url=clone_url,
        base_files={LEAN_PATH: LEAN_MODULE, DOC_PATH: BASE_DOC},
    )
    server.register_token("bob-token", "bob")
    server.add_issue(
        number=issue,
        title="Infinitely many primes",
        body=issue_body(theorem_id=THEOREM_ID, lean_file=LEAN_PATH, lean_name=QUALIFIED),
    )
    return World(server=server, upstream=upstream, clone_url=clone_url)


def make_config(world: World, *, login: str, token: str, tmp_path: Path) -> WorkerConfig:
    return WorkerConfig(
        github=GitHubConfig(token=token, api=world.server.base_url, login=login, fork_owner=login),
        repository=RepositoryConfig(
            owner="OpenPolymath",
            name="openpolymath",
            clone_url=world.clone_url,
            default_branch="main",
        ),
        translator=TranslatorSettings(
            base_url="https://llm.invalid/v1",
            api_key="test-key",
            reasoning_model="reasoner",
            execution_model="executor",
        ),
        identity=IdentitySettings(name=f"{login.title()} Worker", email=f"{login}@example.test"),
        worker=WorkerSettings(
            poll_interval_seconds=0.0,
            poll_timeout_seconds=6.0,
            max_repair_rounds=2,
            extractor_backend="source",
        ),
    )


def make_pipeline(script_lines: list[str]) -> TranslationPipeline:
    router = ProviderRouter(MockProvider([PLAN]), MockProvider(script_lines))
    return TranslationPipeline(
        router=router,
        index=MathlibIndex([]),
        compiler=ScriptedCompiler([None]),
    )


@pytest.fixture()
def world(tmp_path):
    built = make_world(tmp_path)
    with built.server:
        yield built


def _runner(world: World, tmp_path: Path, *, login: str = "alice", token: str = "alice-token",
            script: list[str] | None = None) -> WorkerRunner:
    config = make_config(world, login=login, token=token, tmp_path=tmp_path)
    pipeline = make_pipeline(script if script is not None else [fenced(LEAN_MODULE_PROVED)])
    return WorkerRunner(
        config,
        client=GitHubClient(config.github),
        pipeline=pipeline,
        compiler=ScriptedCompiler([None]),
        verifier_compiler=FakeVerifierCompiler(),
        sleep=lambda _: None,
        now=lambda: datetime.now(timezone.utc),
        workspace_root=tmp_path / "workspace",
        extractor_backend="source",
    )


def test_worker_opens_a_verified_pull_request(world, tmp_path) -> None:
    runner = _runner(world, tmp_path)
    result = runner.run(only_issue=1)
    assert len(result) == 1
    outcome = result[0]
    assert outcome.status == "pr_opened", outcome.message
    assert outcome.pr_number == 1
    assert outcome.trajectory_hash and outcome.trajectory_hash.startswith("sha256:")
    assert outcome.dag_hash and outcome.dag_hash.startswith("sha256:")
    assert outcome.contributors

    pulls = world.server.pulls()
    assert len(pulls) == 1
    pull = pulls[0]
    assert "Closes #1" in pull["body"]
    assert "The OpenPolymath Collaboration" in pull["body"]
    assert pull["head"].startswith("alice:")
    assert "trajectory" in pull["body"].lower()

    branch = pull["head"].split(":", 1)[1]
    files = world.server.state.branch_files(branch)
    assert LEAN_PATH in files
    assert DOC_PATH in files
    assert any(path.endswith(".jsonl") for path in files)
    assert any(path.endswith(".json") for path in files)

    published_lean = files[LEAN_PATH]
    assert "sorry" not in published_lean
    assert "Nat.exists_infinite_primes" in published_lean

    # P2: publishing goes through the Git Data API as one commit, not one commit
    # per file through the Contents API.
    assert world.server.state.git_data_calls >= 3
    commit_sha = world.server.state.refs.get(branch)
    assert commit_sha and commit_sha in world.server.state.commits
    assert world.server.state.commits[commit_sha]["parents"]
    assert len(world.server.state.commits) == 1
    assert world.server.state.branches.get(branch, {}) == {}

    published_doc = files[DOC_PATH]
    assert "status: verified" in published_doc
    assert "sha256:" in published_doc
    assert "## Contributors" not in published_doc  # contributor block lives in frontmatter

    comments = world.server.comments(1)
    assert any(comment["body"].startswith("/claim") for comment in comments)
    assert any(comment["body"].startswith("/done") for comment in comments)


FORM_BODY = """### Theorem id

openpolymath.number_theory.primes

### Lean declaration name

OpenPolymath.NumberTheory.exists_prime_gt

### Paired Lean file

theorems/number_theory/primes.lean

### Natural-language statement

For every natural number n there is a prime p with n < p.

### Source reference

Euclid, Elements IX.20
"""


def test_worker_picks_up_a_github_issue_form_task(world, tmp_path) -> None:
    world.server.add_issue(number=2, title="Form-created task", body=FORM_BODY)
    runner = _runner(world, tmp_path)
    outcome = runner.run(only_issue=2, dry_run=True)[0]
    assert outcome.status == "dry_run", outcome.message


def test_issue_form_metadata_validates_for_the_worker() -> None:
    from rosettalean_worker.runner import parse_issue_metadata

    metadata = parse_issue_metadata(FORM_BODY)
    assert metadata["theorem_id"] == "openpolymath.number_theory.primes"
    assert metadata["lean_file"] == "theorems/number_theory/primes.lean"
    assert metadata["lean_name"] == "OpenPolymath.NumberTheory.exists_prime_gt"
    assert metadata["statement"].startswith("For every natural number")
    assert metadata["source_ref"] == "Euclid, Elements IX.20"


def test_second_worker_loses_the_claim(world, tmp_path) -> None:
    first = _runner(world, tmp_path)
    first_outcome = first.run(only_issue=1)[0]
    assert first_outcome.status == "pr_opened", first_outcome.message
    second = _runner(world, tmp_path, login="bob", token="bob-token")
    outcome = second.run(only_issue=1)[0]
    assert outcome.status == "claim_lost"
    assert "alice" in outcome.message


def test_dry_run_verifies_without_publishing(world, tmp_path) -> None:
    runner = _runner(world, tmp_path)
    outcome = runner.run(only_issue=1, dry_run=True)[0]
    assert outcome.status == "dry_run"
    assert outcome.message.startswith("change verified locally")
    assert world.server.pulls() == []


def test_failure_releases_the_claim_and_reports(world, tmp_path) -> None:
    runner = _runner(world, tmp_path, script=[fenced(LEAN_MODULE)])
    outcome = runner.run(only_issue=1)[0]
    assert outcome.status == "failed"
    assert "formalisation failed" in outcome.message
    comments = world.server.comments(1)
    assert any("could not complete this task" in comment["body"] for comment in comments)
    assert any(comment["body"].startswith("/release") for comment in comments)
    labels = {label["name"] for label in world.server.state.find_issue(1)["labels"]}
    assert "claimed" not in labels


def test_issue_without_metadata_is_not_selected(world, tmp_path) -> None:
    world.server.add_issue(number=2, title="No metadata", body="just text", labels=["status:open"])
    runner = _runner(world, tmp_path)
    issues = runner.select_issues(limit=5)
    assert [issue.number for issue in issues] == [1]


def test_runner_translate_pipeline_missing_issue(tmp_path) -> None:
    from rosettalean_worker.runner import WorkerFailure

    built = make_world(tmp_path)
    with built.server:
        config = make_config(built, login="alice", token="alice-token", tmp_path=tmp_path)
        runner = WorkerRunner(config, client=GitHubClient(config.github),
                              pipeline=make_pipeline([fenced(LEAN_MODULE_PROVED)]),
                              compiler=ScriptedCompiler([None]),
                              verifier_compiler=FakeVerifierCompiler(), sleep=lambda _: None,
                              workspace_root=tmp_path / "ws", extractor_backend="source")
        outcome = runner.run(only_issue=99)[0]
        assert outcome.status == "failed"
