"""Contract v1.0 mode tests: claim referee, claim GC, attribution sync and summary.

Every mode runs as a real subprocess against one in-process threaded HTTPS mock
implementing the minimal GitHub REST surface the scripts use: repository read,
issue read/list, comment list/create, label add/remove, with bearer-token
authentication. No network, no Lean, no Docker.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import tomllib
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest
import yaml

from helpers import LEAN_MODULE_PROVED, commit_all, init_git_repo, manifest_text, unified_diff, write_repo
from rosettalean_verifier.frontmatter import parse_frontmatter_text

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "action" / "scripts"
JOINT = "The OpenPolymath Collaboration"
LEAN_PATH = "theorems/number_theory/primes.lean"
DOC_PATH = "theorems/number_theory/primes.md"
SCRIPT_TIMEOUT = 180


# --------------------------------------------------------------------------- #
# GitHub REST mock (in-test, threaded standard-library HTTPServer)
# --------------------------------------------------------------------------- #
def _iso(offset_seconds: float = 0.0) -> str:
    stamp = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


class MockGitHubState:
    def __init__(self, *, owner: str, repo: str, token: str, login: str = "github-actions[bot]") -> None:
        self.owner = owner
        self.repo = repo
        self.token = token
        self.login = login
        self.issues = {}
        self.comments = {}
        self.commit_pulls = {}
        self.forbid_label_writes = False
        self.next_comment_id = 1
        self.requests = []
        self.auth_failures = 0

    def add_issue(self, number, *, labels=(), state="open", title="Task", body="", author="openpolymath-bot", is_pr=False):
        payload = {
            "number": number,
            "title": title,
            "body": body,
            "state": state,
            "labels": [{"name": label} for label in labels],
            "user": {"login": author},
            "created_at": _iso(-3600),
            "html_url": "https://example.test/" + self.owner + "/" + self.repo + "/issues/" + str(number),
        }
        if is_pr:
            payload["pull_request"] = {
                "url": "https://example.test/pulls/" + str(number),
            }
        self.issues[number] = payload
        self.comments.setdefault(number, [])

    def add_comment(self, number, body, *, author="alice", created_at=None):
        comment = {
            "id": self.next_comment_id,
            "body": body,
            "user": {"login": author},
            "created_at": created_at or _iso(),
            "html_url": "https://example.test/comments/" + str(self.next_comment_id),
        }
        self.next_comment_id += 1
        self.comments.setdefault(number, []).append(comment)
        return comment

    def labels_of(self, number):
        return {label["name"] for label in self.issues[number]["labels"]}

    def set_label(self, number, label, present):
        issue = self.issues[number]
        current = {entry["name"] for entry in issue["labels"]}
        if present and label not in current:
            issue["labels"].append({"name": label})
        elif not present:
            issue["labels"] = [entry for entry in issue["labels"] if entry["name"] != label]


class _MockHandler(BaseHTTPRequestHandler):
    state: MockGitHubState

    def log_message(self, format, *args):  # noqa: A002 - silence the access log
        return

    def _json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            parsed = json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _authorized(self):
        header = self.headers.get("Authorization", "")
        token = header[len("Bearer "):] if header.startswith("Bearer ") else ""
        if token != self.state.token:
            self.state.auth_failures += 1
            self._json(401, {"message": "Bad credentials"})
            return False
        return True

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")

    def do_PATCH(self):
        self._route("PATCH")

    def _route(self, method):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = {key: value[0] for key, value in parse_qs(parsed.query).items()}
        self.state.requests.append((method, path))
        if not self._authorized():
            return
        parts = [part for part in path.split("/") if part]
        if len(parts) < 3 or parts[0] != "repos":
            self._json(404, {"message": "not found"})
            return
        owner, repo = parts[1], parts[2]
        if owner != self.state.owner or repo != self.state.repo:
            self._json(404, {"message": "unknown repository"})
            return
        rest = parts[3:]
        if not rest:
            if method == "GET":
                self._json(200, {"full_name": owner + "/" + repo, "default_branch": "main"})
            else:
                self._json(405, {"message": "method not allowed"})
            return
        if rest[0] == "commits" and len(rest) >= 3 and rest[2] == "pulls" and method == "GET":
            self._json(200, self.state.commit_pulls.get(rest[1], []))
            return
        if rest[0] != "issues":
            self._json(404, {"message": "not found"})
            return
        self._issues(method, rest[1:], query)

    def _issues(self, method, rest, query):
        if not rest:
            if method != "GET":
                self._json(405, {"message": "method not allowed"})
                return
            state_filter = query.get("state", "open")
            requested = [label for label in (query.get("labels") or "").split(",") if label]
            items = []
            for issue in self.state.issues.values():
                if state_filter != "all" and issue["state"] != state_filter:
                    continue
                labels = {entry["name"] for entry in issue["labels"]}
                if requested and not all(label in labels for label in requested):
                    continue
                items.append(issue)
            items.sort(key=lambda item: item["number"])
            self._json(200, items)
            return
        if rest[0] == "comments" and len(rest) >= 2 and method == "PATCH":
            comment_id = int(rest[1])
            payload = self._read_body()
            for comments in self.state.comments.values():
                for comment in comments:
                    if comment["id"] == comment_id:
                        comment["body"] = str(payload.get("body", comment["body"]))
                        self._json(200, comment)
                        return
            self._json(404, {"message": "comment not found"})
            return
        number = int(rest[0])
        issue = self.state.issues.get(number)
        if issue is None:
            self._json(404, {"message": "Not Found"})
            return
        if len(rest) == 1:
            if method == "GET":
                self._json(200, issue)
            else:
                self._json(405, {"message": "method not allowed"})
            return
        action = rest[1]
        if action == "comments":
            if method == "GET":
                self._json(200, self.state.comments.get(number, []))
                return
            if method == "POST":
                payload = self._read_body()
                created = self.state.add_comment(number, str(payload.get("body", "")), author=self.state.login)
                self._json(201, created)
                return
            self._json(405, {"message": "method not allowed"})
            return
        if action == "labels":
            if method in ("POST", "DELETE") and self.state.forbid_label_writes:
                self._json(403, {"message": "Resource not accessible by integration"})
                return
            if method == "POST":
                payload = self._read_body()
                for label in payload.get("labels", []) or []:
                    self.state.set_label(number, str(label), True)
                self._json(200, issue["labels"])
                return
            if method == "DELETE" and len(rest) >= 3:
                self.state.set_label(number, rest[2], False)
                self._json(200, issue["labels"])
                return
            self._json(405, {"message": "method not allowed"})
            return
        self._json(404, {"message": "not found"})


class MockGitHub:
    def __init__(self, owner="OpenPolymath", repo="openpolymath", *, token="test-token", login="github-actions[bot]"):
        self.state = MockGitHubState(owner=owner, repo=repo, token=token, login=login)
        handler = type("_BoundMockHandler", (_MockHandler,), {"state": self.state})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def api_url(self):
        return "http://127.0.0.1:" + str(self._server.server_address[1])

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()

    def add_issue(self, number, **kwargs):
        return self.state.add_issue(number, **kwargs)

    def add_comment(self, number, body, **kwargs):
        return self.state.add_comment(number, body, **kwargs)

    def labels(self, number):
        return self.state.labels_of(number)

    def comments(self, number):
        return list(self.state.comments.get(number, []))


# --------------------------------------------------------------------------- #
# Subprocess helpers
# --------------------------------------------------------------------------- #
def _env(repo: Path, report_dir: Path, **extra):
    env = dict(os.environ)
    env["GITHUB_WORKSPACE"] = str(repo)
    env["REPORT_DIR"] = str(report_dir)
    env["CONFIG"] = "rosettalean.toml"
    env["PYTHONPATH"] = os.pathsep.join(
        str(ROOT / name) for name in ("verifier", "translator", "worker", "lean_meta")
    )
    for key in (
        "GITHUB_TOKEN",
        "GITHUB_REPOSITORY",
        "GITHUB_API_URL",
        "ISSUE_NUMBER",
        "COMMENT_BODY",
        "COMMENT_AUTHOR",
        "MODE",
        "SANDBOX",
        "ALLOW_LOCAL",
        "ALLOW_LOCAL_SANDBOX",
        "BASE_SHA",
        "HEAD_SHA",
        "IS_PR",
        "PR_AUTHOR",
        "EXTRACTOR_BACKEND",
        "WORKFLOW",
        "GITHUB_OUTPUT",
        "GITHUB_STEP_SUMMARY",
    ):
        env.pop(key, None)
    env.update({key: str(value) for key, value in extra.items()})
    return env


def _run(script, env, *, cwd):
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script)],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=SCRIPT_TIMEOUT,
    )


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _read_outputs(path: Path):
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            values[key] = value
    return values


@pytest.fixture()
def simple_repo(tmp_path):
    root = write_repo(
        tmp_path / "repo",
        {"lakefile.toml": 'name = "openpolymath"\n'},
        manifest=manifest_text(),
    )
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    return root, report_dir


def _seed_lease(gh, number, login, offset_seconds, *, created_at=None, labels=("status:open", "claimed")):
    gh.add_issue(number, labels=list(labels))
    return gh.add_comment(
        number,
        "/claimed-by @" + login + " until " + _iso(offset_seconds),
        author="github-actions[bot]",
        created_at=created_at,
    )


# --------------------------------------------------------------------------- #
# claim mode
# --------------------------------------------------------------------------- #
def test_claim_grants_lease_and_is_idempotent(simple_repo):
    repo, report_dir = simple_repo
    with MockGitHub() as gh:
        gh.add_issue(7, labels=["status:open"])
        env = _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
            ISSUE_NUMBER="7",
            COMMENT_BODY="/claim worker-abc123",
            COMMENT_AUTHOR="alice",
        )
        proc = _run("claim.py", env, cwd=repo)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "claimed" in gh.labels(7)
        comments = gh.comments(7)
        assert len(comments) == 1
        first_line = comments[0]["body"].strip().splitlines()[0]
        parts = first_line.split()
        assert parts[0] == "/claimed-by"
        assert parts[1] == "@alice"
        assert parts[2] == "until"
        until = datetime.fromisoformat(parts[3].replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        assert now + timedelta(hours=1.5) <= until <= now + timedelta(hours=2.5)
        report = _read_json(report_dir / "claim.json")
        assert report["ok"] is True
        assert report["outcome"] == "granted"
        assert report["active_leases"] == 0
        assert report["checked"] >= 1

        # A redelivered webhook or a repeated /claim must not duplicate the lease.
        proc = _run("claim.py", _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
            ISSUE_NUMBER="7",
            COMMENT_BODY="/claim worker-abc123",
            COMMENT_AUTHOR="alice",
        ), cwd=repo)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert len(gh.comments(7)) == 1
        assert _read_json(report_dir / "claim.json")["outcome"] == "already_claimed"
        assert gh.state.auth_failures == 0


def test_claim_refused_at_max_active_claims(simple_repo):
    repo, report_dir = simple_repo
    with MockGitHub() as gh:
        for number in (21, 22, 23):
            _seed_lease(gh, number, "alice", 3600)
        gh.add_issue(24, labels=["status:open"])
        env = _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
            ISSUE_NUMBER="24",
            COMMENT_BODY="/claim worker-abc123",
            COMMENT_AUTHOR="alice",
        )
        proc = _run("claim.py", env, cwd=repo)
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert "claimed" not in gh.labels(24)
        comments = gh.comments(24)
        assert len(comments) == 1
        refusal = comments[0]["body"].lower()
        assert "refused" in refusal
        assert "max_active_claims_per_user" in refusal
        report = _read_json(report_dir / "claim.json")
        assert report["ok"] is False
        assert report["outcome"] == "refused_limit"
        assert report["active_leases"] == 3
        assert report["max_active_claims"] == 3


def test_release_by_non_holder_is_rejected(simple_repo):
    repo, report_dir = simple_repo
    with MockGitHub() as gh:
        _seed_lease(gh, 31, "alice", 3600)
        env = _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
            ISSUE_NUMBER="31",
            COMMENT_BODY="/release worker-bob",
            COMMENT_AUTHOR="bob",
        )
        proc = _run("claim.py", env, cwd=repo)
        assert proc.returncode == 1, proc.stdout + proc.stderr
        assert "claimed" in gh.labels(31)
        assert len(gh.comments(31)) == 1
        report = _read_json(report_dir / "claim.json")
        assert report["ok"] is False
        assert report["outcome"] == "refused_not_holder"
        assert "alice" in " ".join(report["errors"])


def test_release_by_holder_removes_label_and_closes_lease(simple_repo):
    repo, report_dir = simple_repo
    with MockGitHub() as gh:
        _seed_lease(gh, 32, "alice", 3600)
        env = _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
            ISSUE_NUMBER="32",
            COMMENT_BODY="/release worker-alice",
            COMMENT_AUTHOR="alice",
        )
        proc = _run("claim.py", env, cwd=repo)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "claimed" not in gh.labels(32)
        closing = gh.comments(32)[-1]["body"]
        assert closing.strip().splitlines()[0].startswith("/release")
        assert "/claimed-by @alice until" in closing
        report = _read_json(report_dir / "claim.json")
        assert report["ok"] is True
        assert report["outcome"] == "released"


def test_claim_ignores_ordinary_issue_comments(simple_repo):
    repo, report_dir = simple_repo
    with MockGitHub() as gh:
        _seed_lease(gh, 33, "alice", 3600)
        env = _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
            ISSUE_NUMBER="33",
            COMMENT_BODY="Thanks, I will start on this now.",
            COMMENT_AUTHOR="bob",
        )
        proc = _run("claim.py", env, cwd=repo)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        report = _read_json(report_dir / "claim.json")
        assert report["outcome"] == "ignored"
        assert "claimed" in gh.labels(33)


# --------------------------------------------------------------------------- #
# claim-gc mode
# --------------------------------------------------------------------------- #
def test_claim_gc_expires_stale_and_malformed_leases(simple_repo):
    repo, report_dir = simple_repo
    with MockGitHub() as gh:
        gh.add_issue(41, labels=["status:open", "claimed"])
        gh.add_comment(
            41,
            "/claimed-by @alice until " + _iso(-72 * 3600),
            author="github-actions[bot]",
            created_at=_iso(-72 * 3600),
        )
        _seed_lease(gh, 42, "bob", 3600)
        gh.add_issue(43, labels=["status:open", "claimed"])
        gh.add_comment(
            43,
            "/claimed-by @carol until not-a-date",
            author="github-actions[bot]",
            created_at=_iso(-72 * 3600),
        )
        env = _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
        )
        proc = _run("claim_gc.py", env, cwd=repo)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "claimed" not in gh.labels(41)
        assert "claimed" in gh.labels(42)
        assert "claimed" not in gh.labels(43)
        release = gh.comments(41)[-1]["body"]
        assert release.strip().splitlines()[0].startswith("/release")
        assert "expired" in release.lower()
        report = _read_json(report_dir / "claim-gc.json")
        assert report["ok"] is True
        assert report["checked"] == 3
        assert report["expired"] == 2
        assert report["kept"] == 1
        assert report["ttl_hours"] == 2.0


# --------------------------------------------------------------------------- #
# attribution-sync mode
# --------------------------------------------------------------------------- #
def _sha256_text(text):
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _verified_doc(*, contributors=None, joint="Stale Collaboration"):
    contributor_lines = "\n".join(
        "  - name: " + json.dumps(item["name"]) + "\n    score: " + str(item["score"])
        for item in (contributors or [{"name": "Old Timer", "score": 99.0}])
    )
    return "\n".join(
        [
            "---",
            'schema_version: "1.0"',
            "id: openpolymath.number_theory.primes",
            'title: "Infinitely many primes"',
            "domain: number_theory",
            "lean_file: " + LEAN_PATH,
            "status: verified",
            'source_ref: "Euclid, Elements IX.20"',
            "dependencies: []",
            "contributors:",
            contributor_lines,
            'joint_attribution: "' + joint + '"',
            'trajectory_hash: "' + _sha256_text("trajectory") + '"',
            'dag_hash: ""',
            'created_at: "2026-01-01T00:00:00Z"',
            'updated_at: "2026-01-01T00:00:00Z"',
            "---",
            "",
            "# Infinitely many primes",
            "",
            "The proof follows Euclid, Elements IX.20.",
            "",
        ]
    )


RSI_BASE_LEAN = """import Mathlib.Data.Nat.Prime.Infinite

namespace OpenPolymath.NumberTheory

theorem exists_prime_gt (n : Nat) : ∃ p, n < p ∧ p.Prime := by
  have hprime : ∀ m : Nat, ∃ q, m < q ∧ q.Prime := fun m => Nat.exists_infinite_primes m
  obtain p, hpn, hp := hprime n
  have step_one : n < p := hpn
  have step_two : p.Prime := hp
  have step_pair : n < p ∧ p.Prime := ⟨step_one, step_two⟩
  exact ⟨p, step_one, step_two⟩

end OpenPolymath.NumberTheory
"""

RSI_HEAD_LEAN = LEAN_MODULE_PROVED


def _build_rsi_repo(tmp_path, *, manifest, head_lean, base_lean=RSI_BASE_LEAN, head_doc=None, base_doc=None, author_changes=True):
    root = write_repo(
        tmp_path / "repo",
        {
            LEAN_PATH: base_lean,
            DOC_PATH: base_doc if base_doc is not None else _verified_doc(),
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest,
    )
    init_git_repo(root)
    base = commit_all(root, "base", name="Ada Lovelace", email="ada@example.com")
    (root / LEAN_PATH).write_text(head_lean, encoding="utf-8")
    (root / DOC_PATH).write_text(head_doc if head_doc is not None else _verified_doc(), encoding="utf-8")
    commit_all(root, "head", name="Bob Stone", email="bob@example.com")
    return root, base


def test_attribution_verify_rsi_cross_branch_failure(tmp_path):
    root = write_repo(
        tmp_path / "repo",
        {
            LEAN_PATH: LEAN_MODULE_PROVED,
            DOC_PATH: "placeholder\n",
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(cross_branch=True),
    )
    init_git_repo(root)
    base = commit_all(root, "base")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text(LEAN_PATH + "\n", encoding="utf-8")
    (report_dir / "change.diff").write_text(
        unified_diff(LEAN_PATH, LEAN_MODULE_PROVED, LEAN_MODULE_PROVED + "\n-- edited\n"),
        encoding="utf-8",
    )
    env = _env(
        root,
        report_dir,
        IS_PR="true",
        BASE_SHA=base,
        PR_AUTHOR="alice",
        EXTRACTOR_BACKEND="source",
        PR_LABELS='["task:conjecture-rsi"]',
    )
    proc = _run("attribution.py", env, cwd=root)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    report = _read_json(report_dir / "attribution.json")
    assert report["ok"] is False
    rsi = report["rsi"]
    assert rsi["status"] == "failed"
    assert rsi["ok"] is False
    rules = {violation["rule"] for violation in rsi["violations"]}
    assert "cross_branch_bridge" in rules
    gate = rsi["details"]["gates"]["cross_branch_bridge"]
    assert gate["status"] == "failed"
    assert report["violations"]
    assert any(violation["rule"] == "cross_branch_bridge" for violation in report["violations"])


def test_attribution_verify_rsi_compression_gate_passes(tmp_path):
    root, base = _build_rsi_repo(tmp_path, manifest=manifest_text(), head_lean=RSI_HEAD_LEAN)
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text(LEAN_PATH + "\n", encoding="utf-8")
    (report_dir / "change.diff").write_text(
        unified_diff(LEAN_PATH, RSI_BASE_LEAN, RSI_HEAD_LEAN),
        encoding="utf-8",
    )
    env = _env(
        root,
        report_dir,
        IS_PR="true",
        BASE_SHA=base,
        PR_AUTHOR="bob",
        EXTRACTOR_BACKEND="source",
        PR_LABELS='["task:refactor-compress"]',
    )
    proc = _run("attribution.py", env, cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = _read_json(report_dir / "attribution.json")
    assert report["ok"] is True
    rsi = report["rsi"]
    assert rsi["ok"] is True
    assert rsi["status"] == "passed"
    compression = rsi["details"]["gates"]["compression_gain"]
    assert compression["status"] == "passed"
    assert compression["gain"] is not None
    assert compression["gain"] >= 0.15
    assert rsi["base_status"] == "verified"
    assert rsi["base_dag_supplied"] is True


def test_attribution_sync_updates_pair_authors_and_sbom(tmp_path):
    root = write_repo(
        tmp_path / "repo",
        {
            LEAN_PATH: LEAN_MODULE_PROVED,
            DOC_PATH: _verified_doc(),
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(),
    )
    init_git_repo(root)
    base = commit_all(root, "base", name="Ada Lovelace", email="ada@example.com")
    head_lean = LEAN_MODULE_PROVED.replace(
        "  obtain ⟨p, hpn, hp⟩ := Nat.exists_infinite_primes n\n  exact ⟨p, hpn, hp⟩",
        "  rcases Nat.exists_infinite_primes n with ⟨p, hpn, hp⟩\n  refine ⟨p, hpn, hp⟩",
    )
    assert head_lean != LEAN_MODULE_PROVED
    (root / LEAN_PATH).write_text(head_lean, encoding="utf-8")
    head = commit_all(root, "revise proof", name="Bob Stone", email="bob@example.com")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    env = _env(
        root,
        report_dir,
        BASE_SHA=base,
        HEAD_SHA="HEAD",
        EXTRACTOR_BACKEND="source",
        WORKFLOW="push",
    )
    proc = _run("attribution_sync.py", env, cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = _read_json(report_dir / "attribution-sync.json")
    assert report["ok"] is True
    assert report["checked"] == 1
    assert report["synced"] == 1
    pair = report["pairs"][0]
    assert pair["ok"] is True
    assert pair["status"] == "verified"
    assert pair["roots"]
    assert "source-heuristic" in pair["backend"]

    parsed = parse_frontmatter_text((root / DOC_PATH).read_text(encoding="utf-8"))
    assert parsed.ok
    names = [entry["name"] for entry in parsed.mapping["contributors"]]
    assert "Ada Lovelace" in names
    assert "Bob Stone" in names
    scores = [float(entry["score"]) for entry in parsed.mapping["contributors"]]
    assert scores == sorted(scores, reverse=True)
    assert parsed.mapping["joint_attribution"] == JOINT
    assert list(parsed.mapping.keys())[-1] == "joint_attribution"

    authors_text = (root / "AUTHORS.md").read_text(encoding="utf-8")
    assert "<!-- rosettalean:authors:start -->" in authors_text
    assert "<!-- rosettalean:authors:end -->" in authors_text
    assert "**" + JOINT + "**" in authors_text
    non_empty = [line for line in authors_text.splitlines() if line.strip()]
    assert non_empty[-1] == "<!-- rosettalean:authors:end -->"
    header = [line for line in non_empty if "Rank" in line and "Contributor" in line][0]
    assert "Role / Identity" in header
    assert "Cumulative Score" in header
    assert "Verified Theorems" in header
    rows = [line for line in non_empty if line.startswith("| ") and "Contributor" not in line and "---" not in line]
    assert rows
    row_scores = [float(line.split("|")[4].strip()) for line in rows]
    assert row_scores == sorted(row_scores, reverse=True)
    assert all(int(line.split("|")[5].strip()) >= 1 for line in rows)
    assert any("Ada Lovelace" in line for line in rows)
    assert any("Bob Stone" in line for line in rows)

    sbom = _read_json(report_dir / "sbom.json")
    assert sbom["totals"]["infrastructure"] >= 1
    entry = sbom["infrastructure"][0]
    assert {"name", "module", "kind"} <= set(entry)

    # Attribution sync must never commit or push: the head commit stays HEAD and
    # the regenerated artifacts are plain working-tree changes.
    log = subprocess.run(
        ["git", "log", "--format=%H", "-n", "2"],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert log.returncode == 0
    assert log.stdout.split()[0] == head
    status = subprocess.run(
        ["git", "status", "--short"],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert DOC_PATH in status.stdout.replace("\\", "/")
    assert "AUTHORS.md" in status.stdout


# --------------------------------------------------------------------------- #
# summarize mode
# --------------------------------------------------------------------------- #
def test_summarize_emits_the_four_outputs(simple_repo):
    repo, report_dir = simple_repo
    (report_dir / "changed-files.txt").write_text("docs/readme.md\n", encoding="utf-8")
    proc = _run("static_admission.py", _env(repo, report_dir), cwd=repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    proc = _run(
        "kernel_check.py",
        _env(repo, report_dir, SANDBOX="local", ALLOW_LOCAL="false"),
        cwd=repo,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    proc = _run("attribution.py", _env(repo, report_dir), cwd=repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    outputs = report_dir.parent / "github-output.txt"
    step_summary = report_dir.parent / "step-summary.md"
    env = _env(
        repo,
        report_dir,
        MODE="verify",
        GITHUB_OUTPUT=str(outputs),
        GITHUB_STEP_SUMMARY=str(step_summary),
    )
    proc = _run("summarize.py", env, cwd=repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    values = _read_outputs(outputs)
    assert values["verdict"] == "pass"
    assert values["checked"] == "1"
    assert values["sorry-count"] == "0"
    assert json.loads(values["changed-paths"]) == ["docs/readme.md"]
    text = step_summary.read_text(encoding="utf-8")
    assert "RosettaLean summary" in text
    assert "PASS" in text


def test_summarize_fails_closed_on_missing_reports_and_unknown_mode(simple_repo):
    repo, report_dir = simple_repo
    outputs = report_dir.parent / "github-output.txt"
    env = _env(repo, report_dir, MODE="verify", GITHUB_OUTPUT=str(outputs))
    proc = _run("summarize.py", env, cwd=repo)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    missing_values = _read_outputs(outputs)
    assert missing_values["verdict"] == "fail"
    assert missing_values["checked"] == "0"
    assert missing_values["sorry-count"] == "0"
    assert json.loads(missing_values["changed-paths"]) == []
    assert "is missing" in proc.stdout

    unknown_out = report_dir.parent / "github-output-unknown.txt"
    proc = _run(
        "summarize.py",
        _env(repo, report_dir, MODE="deploy", GITHUB_OUTPUT=str(unknown_out)),
        cwd=repo,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "unknown mode" in proc.stdout
    assert _read_outputs(unknown_out)["verdict"] == "fail"


# --------------------------------------------------------------------------- #
# action.yml contract
# --------------------------------------------------------------------------- #
def test_action_yml_mode_contract_and_input_validation(tmp_path):
    data = yaml.safe_load((ROOT / "action" / "action.yml").read_text(encoding="utf-8"))
    inputs = data["inputs"]
    assert inputs["mode"]["default"] == "verify"
    for mode in ("verify", "claim", "claim-gc", "attribution-sync"):
        assert mode in inputs["mode"]["description"]
    assert inputs["sandbox"]["default"] == "docker"
    for sandbox in ("docker", "auto", "local"):
        assert sandbox in inputs["sandbox"]["description"]
    assert inputs["allow-local"]["default"] == "false"

    outputs = data["outputs"]
    for name in ("verdict", "checked", "sorry-count", "changed-paths"):
        expected = "$" + "{{ steps.summarize.outputs." + name + " }}"
        assert outputs[name]["value"] == expected
    for name in ("report", "attribution", "contributor-block"):
        assert name in outputs

    steps = data["runs"]["steps"]
    ids = {step.get("id"): step for step in steps if step.get("id")}
    assert ids["validate"]["run"].count("validate_inputs.py") == 1
    assert ids["summarize"] is steps[-1]
    assert ids["summarize"]["if"] == "always()"
    assert "summarize.py" in ids["summarize"]["run"]
    assert "steps.validate.outputs.mode" in ids["summarize"]["env"]["MODE"]

    for script in ("static_admission.py", "kernel_check.py", "attribution.py", "comment.py", "combine.py"):
        step = next(step for step in steps if script in str(step.get("run", "")))
        assert "steps.validate.outputs.mode == 'verify'" in str(step.get("if", ""))

    kernel = ids["kernel"]
    assert kernel["env"]["SANDBOX"] == "$" + "{{ inputs.sandbox }}"
    assert kernel["env"]["ALLOW_LOCAL"] == "$" + "{{ inputs.allow-local }}"
    assert "allow-local-sandbox" not in inputs

    resolve = ids["sandbox_image"]
    assert "resolve_sandbox_image.py" in resolve["run"]
    build = next(step for step in steps if "docker build" in str(step.get("run", "")))
    assert "--build-arg" in build["run"]
    assert "LEAN_TOOLCHAIN" in build["run"]
    assert build["env"]["IMAGE"] == "$" + "{{ steps.sandbox_image.outputs.image }}"
    lake_cache = ids["lake-cache"]
    assert "steps.sandbox_image.outputs.toolchain-hash" in lake_cache["with"]["key"]

    claim = ids["claim"]
    for key in ("GITHUB_TOKEN", "GITHUB_REPOSITORY", "GITHUB_API_URL", "ISSUE_NUMBER", "COMMENT_BODY", "COMMENT_AUTHOR", "CONFIG"):
        assert key in claim["env"]
    claim_gc = ids["claim_gc"]
    for key in ("GITHUB_TOKEN", "GITHUB_REPOSITORY", "GITHUB_API_URL", "CONFIG"):
        assert key in claim_gc["env"]
    sync = ids["attribution_sync"]
    for key in ("GITHUB_WORKSPACE", "BASE_SHA", "HEAD_SHA", "CONFIG", "WORKFLOW"):
        assert key in sync["env"]

    # The whitelist logic actually executes, and unknown values fail closed.
    outputs_path = tmp_path / "validate-output.txt"
    validate_env = _validation_env(
        MODE="claim-gc", SANDBOX="auto", ALLOW_LOCAL="false", GITHUB_OUTPUT=str(outputs_path)
    )
    proc = _run("validate_inputs.py", validate_env, cwd=ROOT)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    values = _read_outputs(outputs_path)
    assert values["mode"] == "claim-gc"
    assert values["sandbox"] == "auto"
    assert values["allow-local"] == "false"

    proc = _run(
        "validate_inputs.py",
        _validation_env(MODE="bogus", SANDBOX="docker", ALLOW_LOCAL="false"),
        cwd=ROOT,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "unsupported mode" in proc.stdout

    proc = _run(
        "validate_inputs.py",
        _validation_env(MODE="verify", SANDBOX="true", ALLOW_LOCAL="false"),
        cwd=ROOT,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "unsupported sandbox" in proc.stdout

    proc = _run(
        "validate_inputs.py",
        _validation_env(MODE="verify", SANDBOX="docker", ALLOW_LOCAL="yes"),
        cwd=ROOT,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "true" in proc.stdout and "false" in proc.stdout


def _validation_env(**extra):
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("GITHUB_") or key in (
            "MODE",
            "SANDBOX",
            "ALLOW_LOCAL",
            "ALLOW_LOCAL_SANDBOX",
            "REPORT_DIR",
            "CONFIG",
        ):
            env.pop(key, None)
    env.update({key: str(value) for key, value in extra.items()})
    return env


def test_resolve_sandbox_image_hashes_the_toolchain(tmp_path):
    root = write_repo(
        tmp_path / "repo",
        {"lakefile.toml": 'name = "openpolymath"\n'},
        manifest=manifest_text(),
    )
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    outputs = tmp_path / "image-output.txt"
    env = _env(
        root,
        report_dir,
        IMAGE="rosettalean/verifier:0.1.0",
        GITHUB_OUTPUT=str(outputs),
    )
    proc = _run("resolve_sandbox_image.py", env, cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    values = _read_outputs(outputs)
    toolchain = "leanprover/lean4:v4.36.0"
    digest = hashlib.sha256(toolchain.encode("utf-8")).hexdigest()[:12]
    assert values["toolchain"] == toolchain
    assert values["toolchain-source"] == "lean-toolchain"
    assert values["toolchain-hash"] == digest
    assert values["image"] == "rosettalean/verifier:" + digest
    assert values["image-repository"] == "rosettalean/verifier"

    (root / "lean-toolchain").unlink()
    fallback_outputs = tmp_path / "image-output-fallback.txt"
    proc = _run(
        "resolve_sandbox_image.py",
        _env(root, report_dir, GITHUB_OUTPUT=str(fallback_outputs)),
        cwd=root,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    fallback = _read_outputs(fallback_outputs)
    assert fallback["toolchain"] == toolchain
    assert fallback["toolchain-source"] == "rosettalean.toml"
    assert fallback["image"] == "rosettalean/verifier:" + digest


def test_forged_lease_from_untrusted_account_is_ignored(simple_repo):
    repo, report_dir = simple_repo
    with MockGitHub() as gh:
        gh.add_issue(11, labels=["status:open"])
        # Attacker forges a valid-looking lease granting themselves the task.
        gh.add_comment(
            11,
            "/claimed-by @alice until " + _iso(2 * 3600),
            author="mallory",
        )
        env = _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
            ISSUE_NUMBER="11",
            COMMENT_BODY="/claim worker-bob",
            COMMENT_AUTHOR="bob",
        )
        proc = _run("claim.py", env, cwd=repo)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        report = _read_json(report_dir / "claim.json")
        assert report["outcome"] == "granted"
        assert report["ignored_forged_leases"] >= 1
        holders = [c["body"].split()[1] for c in gh.comments(11) if c["body"].startswith("/claimed-by @")]
        assert holders[-1] == "@bob"


def test_renew_by_holder_extends_the_lease_without_a_second_claim(simple_repo):
    repo, report_dir = simple_repo
    with MockGitHub() as gh:
        gh.add_issue(12, labels=["status:open", "claimed"])
        gh.add_comment(12, "/claimed-by @alice until " + _iso(3600), author="github-actions[bot]")
        env = _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
            ISSUE_NUMBER="12",
            COMMENT_BODY="/renew worker-alice",
            COMMENT_AUTHOR="alice",
        )
        proc = _run("claim.py", env, cwd=repo)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        report = _read_json(report_dir / "claim.json")
        assert report["outcome"] == "renewed"
        assert report["lease_until"]
        assert "claimed" in gh.labels(12)
        assert not any(comment["body"].startswith("/claim ") for comment in gh.comments(12))
        leases = [comment["body"] for comment in gh.comments(12) if comment["body"].startswith("/claimed-by @")]
        assert len(leases) == 2
        assert report["renewed_from"]


def test_renew_by_non_holder_is_rejected(simple_repo):
    repo, report_dir = simple_repo
    with MockGitHub() as gh:
        gh.add_issue(13, labels=["status:open", "claimed"])
        gh.add_comment(13, "/claimed-by @alice until " + _iso(3600), author="github-actions[bot]")
        env = _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
            ISSUE_NUMBER="13",
            COMMENT_BODY="/renew worker-bob",
            COMMENT_AUTHOR="bob",
        )
        proc = _run("claim.py", env, cwd=repo)
        assert proc.returncode == 1
        report = _read_json(report_dir / "claim.json")
        assert report["outcome"] == "refused_not_holder"


def test_release_by_non_holder_is_rejected(simple_repo):
    repo, report_dir = simple_repo
    with MockGitHub() as gh:
        gh.add_issue(14, labels=["status:open", "claimed"])
        gh.add_comment(14, "/claimed-by @alice until " + _iso(3600), author="github-actions[bot]")
        env = _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
            ISSUE_NUMBER="14",
            COMMENT_BODY="/release worker-bob",
            COMMENT_AUTHOR="bob",
        )
        proc = _run("claim.py", env, cwd=repo)
        assert proc.returncode == 1
        report = _read_json(report_dir / "claim.json")
        assert report["outcome"] == "refused_not_holder"
        assert "claimed" in gh.labels(14)


def test_attribution_sync_preserves_authors_prose_and_updates_index_and_papers(tmp_path):
    root = write_repo(
        tmp_path / "repo",
        {
            LEAN_PATH: LEAN_MODULE_PROVED,
            DOC_PATH: _verified_doc(),
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(),
    )
    (root / "trajectories" / "number_theory").mkdir(parents=True)
    (root / "trajectories" / "number_theory" / "primes.jsonl").write_text(
        '{"type": "header"}\n{"type": "final"}\n', encoding="utf-8"
    )
    (root / "papers" / "sbom").mkdir(parents=True)
    authors_before = (
        "# Authors\n\n"
        "This file explains the attribution policy and the five columns below.\n"
        "Do not delete this prose.\n\n"
        "<!-- rosettalean:authors:start -->\n"
        "<!-- rosettalean:authors:end -->\n\n"
        "## Policy\n\n"
        "Contributions are 0-100 and joint attribution is last.\n"
    )
    (root / "AUTHORS.md").write_text(authors_before, encoding="utf-8")
    init_git_repo(root)
    base = commit_all(root, "base", name="Ada Lovelace", email="ada@example.com")
    head_lean = LEAN_MODULE_PROVED.replace(
        "  obtain \u27e8p, hpn, hp\u27e9 := Nat.exists_infinite_primes n\n  exact \u27e8p, hpn, hp\u27e9",
        "  rcases Nat.exists_infinite_primes n with \u27e8p, hpn, hp\u27e9\n  refine \u27e8p, hpn, hp\u27e9",
    )
    (root / LEAN_PATH).write_text(head_lean, encoding="utf-8")
    commit_all(root, "revise proof", name="Bob Stone", email="bob@example.com")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    env = _env(
        root,
        report_dir,
        BASE_SHA=base,
        HEAD_SHA="HEAD",
        EXTRACTOR_BACKEND="source",
        WORKFLOW="push",
    )
    proc = _run("attribution_sync.py", env, cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = _read_json(report_dir / "attribution-sync.json")

    authors_after = (root / "AUTHORS.md").read_text(encoding="utf-8")
    assert authors_after.startswith("# Authors\n\nThis file explains the attribution policy")
    assert "## Policy" in authors_after
    assert "Contributions are 0-100" in authors_after
    assert "Ada Lovelace" in authors_after

    index_path = root / "trajectories" / "index.toml"
    assert index_path.is_file()
    index_text = index_path.read_text(encoding="utf-8")
    assert "theorem_file = \"theorems/number_theory/primes.lean\"" in index_text
    assert "sha256:" in index_text
    assert report["artifacts"].get("trajectory_index")

    papers = sorted((root / "papers" / "sbom").glob("*.toml"))
    assert papers, "papers/sbom toml should be generated when the directory exists"
    paper_text = papers[0].read_text(encoding="utf-8")
    paper_data = tomllib.loads(paper_text)
    assert isinstance(paper_data.get("infrastructure_count"), int)
    assert paper_data["infrastructure_count"] == len(paper_data["infrastructure"])
    assert "infrastructure_count" not in paper_data["infrastructure"]
    assert report["artifacts"].get("papers_sbom")


def test_ordinary_proof_pr_without_rsi_label_is_not_blocked(tmp_path):
    root = write_repo(
        tmp_path / "repo",
        {
            LEAN_PATH: LEAN_MODULE_PROVED,
            DOC_PATH: "placeholder\n",
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(cross_branch=True),
    )
    init_git_repo(root)
    base = commit_all(root, "base")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text(LEAN_PATH + "\n", encoding="utf-8")
    (report_dir / "change.diff").write_text(
        unified_diff(LEAN_PATH, LEAN_MODULE_PROVED, LEAN_MODULE_PROVED + "\n-- edited\n"),
        encoding="utf-8",
    )
    env = _env(
        root,
        report_dir,
        IS_PR="true",
        BASE_SHA=base,
        PR_AUTHOR="alice",
        EXTRACTOR_BACKEND="source",
    )
    proc = _run("attribution.py", env, cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = _read_json(report_dir / "attribution.json")
    assert report["ok"] is True
    assert report["rsi"]["ok"] is True
    assert report["rsi"]["status"] == "passed"
    assert report["rsi"]["details"]["scope"]["in_scope"] is False
    assert report["rsi"]["details"]["gates"]["cross_branch_bridge"]["status"] == "informational"

def test_attribution_reads_linked_issue_rsi_label(tmp_path):
    root = write_repo(
        tmp_path / "repo",
        {
            LEAN_PATH: LEAN_MODULE_PROVED,
            DOC_PATH: "placeholder\n",
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(cross_branch=True),
    )
    init_git_repo(root)
    base = commit_all(root, "base")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    (report_dir / "changed-files.txt").write_text(LEAN_PATH + "\n", encoding="utf-8")
    (report_dir / "change.diff").write_text(
        unified_diff(LEAN_PATH, LEAN_MODULE_PROVED, LEAN_MODULE_PROVED + "\n-- edited\n"),
        encoding="utf-8",
    )
    with MockGitHub() as gh:
        # The linked issue carries the RSI label even though the PR itself does not.
        gh.add_issue(7, labels=["status:open", "task:conjecture-rsi"])
        env = _env(
            root,
            report_dir,
            IS_PR="true",
            BASE_SHA=base,
            PR_AUTHOR="alice",
            PR_BODY="This work Closes #7",
            PR_LABELS="[]",
            REPOSITORY="OpenPolymath/openpolymath",
            TOKEN="test-token",
            GITHUB_API_URL=gh.api_url,
            EXTRACTOR_BACKEND="source",
        )
        proc = _run("attribution.py", env, cwd=root)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    report = _read_json(report_dir / "attribution.json")
    assert report["ok"] is False
    assert report["rsi"]["details"]["scope"]["in_scope"] is True
    rules = {violation["rule"] for violation in report["rsi"]["violations"]}
    assert "cross_branch_bridge" in rules


def test_claim_gc_cleans_closed_issues_carrying_claimed_and_status_open(simple_repo):
    repo, report_dir = simple_repo
    with MockGitHub() as gh:
        # Open issue keeps active lease; closed issues have stale claimed/status:open stripped.
        _seed_lease(gh, 51, "alice", 3600)
        gh.add_issue(52, state="closed", labels=["status:open", "claimed"])
        gh.add_comment(52, "/claimed-by @alice until " + _iso(3600), author="github-actions[bot]")
        gh.add_issue(53, state="closed", labels=["status:open"])
        env = _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
        )
        proc = _run("claim_gc.py", env, cwd=repo)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "claimed" in gh.labels(51)
        assert gh.labels(52) == set()
        assert gh.labels(53) == set()
        report = _read_json(report_dir / "claim-gc.json")
        assert report["ok"] is True
        assert report["closed_cleaned"] == 2
        assert report["checked"] == 2
        assert report["kept"] == 1
        # Closed issue cleanup must not spam /release comments.
        assert len(gh.comments(52)) == 1


def test_claim_ignores_closed_issues_in_max_active_claims(simple_repo):
    repo, report_dir = simple_repo
    with MockGitHub() as gh:
        # 3 closed issues still carrying 'claimed' must not block an open /claim.
        for number in (61, 62, 63):
            gh.add_issue(number, state="closed", labels=["status:open", "claimed"])
            gh.add_comment(number, "/claimed-by @alice until " + _iso(3600), author="github-actions[bot]")
        gh.add_issue(64, labels=["status:open"])
        env = _env(
            repo,
            report_dir,
            GITHUB_TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
            ISSUE_NUMBER="64",
            COMMENT_BODY="/claim worker-alice",
            COMMENT_AUTHOR="alice",
        )
        proc = _run("claim.py", env, cwd=repo)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        report = _read_json(report_dir / "claim.json")
        assert report["outcome"] == "granted"
        assert report["active_leases"] == 0


def test_attribution_sync_reconciles_closed_issue_labels_from_commit_and_pr_body(tmp_path):
    root = write_repo(
        tmp_path / "repo",
        {
            LEAN_PATH: LEAN_MODULE_PROVED,
            DOC_PATH: _verified_doc(),
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(),
    )
    init_git_repo(root)
    base = commit_all(root, "base", name="Ada Lovelace", email="ada@example.com")
    head_lean = LEAN_MODULE_PROVED.replace(
        "  obtain \u27e8p, hpn, hp\u27e9 := Nat.exists_infinite_primes n\n  exact \u27e8p, hpn, hp\u27e9",
        "  rcases Nat.exists_infinite_primes n with \u27e8p, hpn, hp\u27e9\n  refine \u27e8p, hpn, hp\u27e9",
    )
    (root / LEAN_PATH).write_text(head_lean, encoding="utf-8")
    # Merge commit message closes #2, #99, #6, #7; PR #10 body (fetched via API) closes #3 and #4.
    head = commit_all(
        root,
        "Merge PR #10 (Closes #2, Closes #99, Closes #6, Closes #7)",
        name="Bob Stone",
        email="bob@example.com",
    )
    report_dir = tmp_path / "reports"
    report_dir.mkdir()

    with MockGitHub() as gh:
        meta_match = f"<!-- rosettalean:meta\nlean_file: {LEAN_PATH}\n-->"
        gh.add_issue(2, state="closed", labels=["status:open", "claimed"], body=meta_match)
        gh.add_issue(3, state="closed", labels=["status:open", "claimed"], body=meta_match)
        gh.add_issue(4, state="open", labels=["status:open", "claimed"], body=meta_match)
        # Red-team P1 PoCs: unrelated closed bug without meta (#99), closed issue for untouched file (#6), closed PR (#7).
        gh.add_issue(99, state="closed", labels=["bug", "status:open"], body="Ordinary bug report")
        gh.add_issue(
            6,
            state="closed",
            labels=["status:open", "claimed"],
            body="<!-- rosettalean:meta\nlean_file: theorems/seed_inequalities/amgm_two.lean\n-->",
        )
        gh.add_issue(7, state="closed", labels=["status:open"], body=meta_match, is_pr=True)
        gh.state.commit_pulls[head] = [{"number": 10, "title": "Close #3", "body": "Fixes #3 and Closes #4"}]
        env = _env(
            root,
            report_dir,
            BASE_SHA=base,
            HEAD_SHA=head,
            EXTRACTOR_BACKEND="source",
            WORKFLOW="push",
            TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
        )
        proc = _run("attribution_sync.py", env, cwd=root)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert gh.labels(2) == {"status:verified"}
        assert gh.labels(3) == {"status:verified"}
        # Still-open issue #4 and all non-matching closed items (#99, #6, #7) must NOT be touched.
        assert gh.labels(4) == {"status:open", "claimed"}
        assert gh.labels(99) == {"bug", "status:open"}
        assert gh.labels(6) == {"status:open", "claimed"}
        assert gh.labels(7) == {"status:open"}
        report = _read_json(report_dir / "attribution-sync.json")
        assert report["ok"] is True
        assert {item["issue"] for item in report["closed_issues"]} == {2, 3}


def test_attribution_sync_degrades_gracefully_without_issues_write(tmp_path):
    root = write_repo(
        tmp_path / "repo",
        {
            LEAN_PATH: LEAN_MODULE_PROVED,
            DOC_PATH: _verified_doc(),
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(),
    )
    init_git_repo(root)
    base = commit_all(root, "base", name="Ada Lovelace", email="ada@example.com")
    head_lean = LEAN_MODULE_PROVED.replace(
        "  obtain \u27e8p, hpn, hp\u27e9 := Nat.exists_infinite_primes n\n  exact \u27e8p, hpn, hp\u27e9",
        "  rcases Nat.exists_infinite_primes n with \u27e8p, hpn, hp\u27e9\n  refine \u27e8p, hpn, hp\u27e9",
    )
    (root / LEAN_PATH).write_text(head_lean, encoding="utf-8")
    head = commit_all(root, "Close verified theorem (Closes #2)", name="Bob Stone", email="bob@example.com")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()

    with MockGitHub() as gh:
        gh.state.forbid_label_writes = True
        gh.add_issue(
            2,
            state="closed",
            labels=["status:open", "claimed"],
            body=f"<!-- rosettalean:meta\nlean_file: {LEAN_PATH}\n-->",
        )
        env = _env(
            root,
            report_dir,
            BASE_SHA=base,
            HEAD_SHA=head,
            EXTRACTOR_BACKEND="source",
            WORKFLOW="push",
            TOKEN="test-token",
            GITHUB_REPOSITORY="OpenPolymath/openpolymath",
            GITHUB_API_URL=gh.api_url,
        )
        proc = _run("attribution_sync.py", env, cwd=root)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        report = _read_json(report_dir / "attribution-sync.json")
        assert report["ok"] is True
        assert report["synced"] == 1
        assert any("issues:write" in w for w in report["warnings"])


def test_attribution_sync_honors_image_env_and_repairs_empty_sbom(tmp_path, monkeypatch):
    import importlib

    sync = importlib.import_module("attribution_sync") if "attribution_sync" in sys.modules else None
    if sync is None:
        if str(SCRIPTS) not in sys.path:
            sys.path.insert(0, str(SCRIPTS))
        sync = importlib.import_module("attribution_sync")
    import rosettalean_meta.driver as meta_driver
    import rosettalean_verifier.sandbox as sandbox_mod

    root = write_repo(
        tmp_path / "repo",
        {
            LEAN_PATH: LEAN_MODULE_PROVED,
            DOC_PATH: _verified_doc(),
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(),
    )
    (root / "papers" / "sbom").mkdir(parents=True)
    # Simulate an earlier fallback SBOM written with infrastructure_count = 0.
    stale_sbom = root / "papers" / "sbom" / "number_theory__primes.toml"
    stale_sbom.write_text(
        '# Generated by the RosettaLean attribution-sync workflow.\n'
        'generated_at = "2026-12-04T00:00:00Z"\n'
        f'theorem_file = "{LEAN_PATH}"\n'
        'dag_hash = "sha256:stale"\n'
        'joint_attribution = "The OpenPolymath Collaboration"\n\n'
        '[infrastructure]\n\n'
        'infrastructure_count = 0\n',
        encoding="utf-8",
    )
    init_git_repo(root)
    base = commit_all(root, "base", name="Ada Lovelace", email="ada@example.com")
    # Second commit touches unrelated README so primes.lean is NOT in changed_lean.
    (root / "README.md").write_text("docs update\n", encoding="utf-8")
    head = commit_all(root, "docs", name="Bob Stone", email="bob@example.com")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()

    seen: dict[str, object] = {}

    class FakeDockerSandbox:
        def __init__(self, config):
            seen["image"] = config.image

        def available(self) -> bool:
            return True

    def fake_extract_artifacts(**kwargs):
        seen["sandbox"] = kwargs.get("sandbox")
        dag = {
            "schema_version": "1.0",
            "target": {"name": "OpenPolymath.NumberTheory.exists_prime_gt", "kind": "theorem"},
            "nodes": [
                {
                    "id": "OpenPolymath.NumberTheory.exists_prime_gt",
                    "short": "exists_prime_gt",
                    "kind": "theorem",
                    "layer": "project",
                    "module": LEAN_PATH,
                    "statement_size": 10,
                    "proof_size": 10,
                    "fanout": 1,
                    "is_root": True,
                    "depends_on": ["Nat.exists_infinite_primes"],
                },
                {
                    "id": "Nat.exists_infinite_primes",
                    "short": "exists_infinite_primes",
                    "kind": "theorem",
                    "layer": "infrastructure",
                    "module": "Mathlib.Data.Nat.Prime.Infinite",
                    "statement_size": 10,
                    "proof_size": 10,
                    "fanout": 0,
                    "is_root": False,
                    "depends_on": [],
                },
            ],
            "edges": [{"from": "OpenPolymath.NumberTheory.exists_prime_gt", "to": "Nat.exists_infinite_primes", "kind": "value"}],
            "roots": ["OpenPolymath.NumberTheory.exists_prime_gt"],
            "sbom": {
                "infrastructure": ["Nat.exists_infinite_primes"],
                "project": ["OpenPolymath.NumberTheory.exists_prime_gt"],
            },
            "metrics": {"node_count": 2, "edge_count": 1, "infrastructure_count": 1, "project_count": 1, "max_depth": 1},
            "generator": {"backend": "lean-meta-docker", "version": "0.1.0"},
            "generated_at": "2026-12-04T00:00:00Z",
        }
        return meta_driver.ExtractionResult(dag=dag, proof_tree=None, backend="lean-meta-docker")

    monkeypatch.setattr(sandbox_mod, "DockerSandbox", FakeDockerSandbox)
    monkeypatch.setattr(sync, "extract_artifacts", fake_extract_artifacts)
    monkeypatch.setattr(sync, "ROOT", root)
    import common as common_mod

    monkeypatch.setattr(common_mod, "ROOT", root)
    monkeypatch.setattr(common_mod, "REPORT_DIR", report_dir)
    monkeypatch.setenv("GITHUB_WORKSPACE", str(root))
    monkeypatch.setenv("REPORT_DIR", str(report_dir))
    monkeypatch.setenv("CONFIG", "rosettalean.toml")
    monkeypatch.setenv("BASE_SHA", base)
    monkeypatch.setenv("HEAD_SHA", head)
    monkeypatch.setenv("EXTRACTOR_BACKEND", "auto")
    monkeypatch.setenv("IMAGE", "rosettalean/verifier:abc123def456")

    rc = sync.main([])
    assert rc == 0
    assert seen["image"] == "rosettalean/verifier:abc123def456"
    assert isinstance(seen["sandbox"], FakeDockerSandbox)
    repaired_text = stale_sbom.read_text(encoding="utf-8")
    repaired_data = tomllib.loads(repaired_text)
    assert repaired_data["backend"] == "lean-meta-docker"
    assert repaired_data["infrastructure_count"] == 1
    assert repaired_data["infrastructure"] == {"Nat.exists_infinite_primes": True}
    assert "infrastructure_count" not in repaired_data["infrastructure"]


def test_attribution_sync_fails_closed_when_lean_backend_has_no_docker(tmp_path, monkeypatch):
    root = write_repo(
        tmp_path / "repo",
        {
            LEAN_PATH: LEAN_MODULE_PROVED,
            DOC_PATH: _verified_doc(),
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(),
    )
    init_git_repo(root)
    base = commit_all(root, "base")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    env = _env(
        root,
        report_dir,
        BASE_SHA=base,
        HEAD_SHA="HEAD",
        EXTRACTOR_BACKEND="lean",
        PATH="",
    )
    # Remove docker from PATH so DockerSandbox.available() is False.
    proc = _run("attribution_sync.py", env, cwd=root)
    assert proc.returncode == 1
    report = _read_json(report_dir / "attribution-sync.json")
    assert report["ok"] is False
    assert any("Docker sandbox" in err for err in report["errors"])


def test_attribution_sync_all_flag_and_md_only_change(tmp_path):
    root = write_repo(
        tmp_path / "repo",
        {
            LEAN_PATH: LEAN_MODULE_PROVED,
            DOC_PATH: _verified_doc(),
            "lakefile.toml": 'name = "openpolymath"\n',
        },
        manifest=manifest_text(),
    )
    (root / "papers" / "sbom").mkdir(parents=True)
    init_git_repo(root)
    base = commit_all(root, "base", name="Ada Lovelace", email="ada@example.com")
    # Modify ONLY the .md file in the second commit (no .lean edit).
    (root / DOC_PATH).write_text(_verified_doc(joint="Old Joint"), encoding="utf-8")
    head = commit_all(root, "update md", name="Bob Stone", email="bob@example.com")
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    env = _env(
        root,
        report_dir,
        BASE_SHA=base,
        HEAD_SHA=head,
        EXTRACTOR_BACKEND="source",
        WORKFLOW="push",
    )
    proc = _run("attribution_sync.py", env, cwd=root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = _read_json(report_dir / "attribution-sync.json")
    assert report["synced"] == 1
    assert report["changed_paths"] == [LEAN_PATH]

    # Now make an unrelated commit and test --all flag.
    (root / "README.md").write_text("hi\n", encoding="utf-8")
    head2 = commit_all(root, "readme")
    proc_all = subprocess.run(
        [sys.executable, str(SCRIPTS / "attribution_sync.py"), "--all"],
        cwd=str(root),
        env=_env(
            root,
            report_dir,
            BASE_SHA=head,
            HEAD_SHA=head2,
            EXTRACTOR_BACKEND="source",
            WORKFLOW="workflow_dispatch",
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=SCRIPT_TIMEOUT,
    )
    assert proc_all.returncode == 0, proc_all.stdout + proc_all.stderr
    report_all = _read_json(report_dir / "attribution-sync.json")
    assert report_all["synced"] == 1
    assert report_all["changed_paths"] == [LEAN_PATH]


def test_write_trajectory_index_escapes_toml_strings(tmp_path, monkeypatch):
    import importlib

    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    sync = importlib.import_module("attribution_sync")
    root = tmp_path / "repo"
    (root / "trajectories").mkdir(parents=True)
    monkeypatch.setattr(sync, "ROOT", root)
    monkeypatch.setattr(sync, "_verified_lean_files", lambda _m: [])
    manifest = type("Manifest", (), {"theorems_root": "theorems", "trajectory_root": "trajectories"})()
    processed = [
        {
            "lean_file": 'theorems/demo/a"b.lean',
            "dag": {
                "target": {"name": "a"},
                "nodes": [{"id": "a", "kind": "theorem", "layer": "project", "depends_on": []}],
                "edges": [],
                "roots": ["a"],
                "sbom": {"infrastructure": [], "project": ["a"]},
                "metrics": {"node_count": 1, "edge_count": 0, "infrastructure_count": 0, "project_count": 1, "max_depth": 0},
                "generator": {"backend": "lean-meta-docker", "version": "0.1.0"},
            },
        }
    ]
    index_path = sync._write_trajectory_index(processed, manifest, '2026-01-01"T00:00:00Z')
    assert index_path is not None
    parsed = tomllib.loads(index_path.read_text(encoding="utf-8"))
    assert parsed["generated_at"] == '2026-01-01"T00:00:00Z'
    assert parsed["trajectory"][0]["theorem_file"] == 'theorems/demo/a"b.lean'


def test_write_trajectory_index_round_trip_no_double_escaping(tmp_path, monkeypatch):
    import importlib

    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    sync = importlib.import_module("attribution_sync")
    root = tmp_path / "repo"
    (root / "trajectories").mkdir(parents=True)
    monkeypatch.setattr(sync, "ROOT", root)
    monkeypatch.setattr(sync, "_verified_lean_files", lambda _m: [])
    manifest = type("Manifest", (), {"theorems_root": "theorems", "trajectory_root": "trajectories"})()

    raw_sha = 'sha256:abc\\def"ghi\njkl\rmno'
    raw_dag = 'sha256:dag\\1"2\n3\r4'
    raw_theorem = 'theorems/demo/a\\b"c.lean'
    index_path = root / "trajectories" / "index.toml"
    index_path.write_text(
        "# RosettaLean trajectory index\n\n"
        "# rosettalean:index:start\n"
        f'generated_at = "{sync._toml_str("2026-01-01T00:00:00Z")}"\n\n'
        "[[trajectory]]\n"
        f'theorem_file = "{sync._toml_str(raw_theorem)}"\n'
        'path = "trajectories/demo/a.jsonl"\n'
        f'sha256 = "{sync._toml_str(raw_sha)}"\n'
        f'dag_hash = "{sync._toml_str(raw_dag)}"\n'
        'status = "verified"\n'
        "# rosettalean:index:end\n",
        encoding="utf-8",
    )

    sync._write_trajectory_index([], manifest, "2026-01-02T00:00:00Z")
    pass1_text = index_path.read_text(encoding="utf-8")
    pass1 = tomllib.loads(pass1_text)

    sync._write_trajectory_index([], manifest, "2026-01-03T00:00:00Z")
    pass2_text = index_path.read_text(encoding="utf-8")
    pass2 = tomllib.loads(pass2_text)

    assert pass1["trajectory"] == pass2["trajectory"]
    entry = pass2["trajectory"][0]
    assert entry["theorem_file"] == raw_theorem
    assert entry["sha256"] == raw_sha
    assert entry["dag_hash"] == raw_dag
    # Ensure the serialized TOML records do not grow extra backslashes across passes.
    assert pass1_text.split("[[trajectory]]", 1)[1] == pass2_text.split("[[trajectory]]", 1)[1]

    # Line-level fallback still handles snippets that fail strict TOML parsing.
    malformed = (
        "broken = [unclosed\n"
        "[[trajectory]]\n"
        'theorem_file = "theorems/demo/fallback\\"x.lean"\n'
        'status = "verified"\n'
    )
    fallback_records = sync._parse_index_records(malformed)
    assert fallback_records == [{"theorem_file": 'theorems/demo/fallback"x.lean', "status": "verified"}]


def test_sbom_repair_candidates_flags_nested_infrastructure_count(tmp_path, monkeypatch):
    import importlib

    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    sync = importlib.import_module("attribution_sync")
    root = tmp_path / "repo"
    sbom_dir = root / "papers" / "sbom"
    sbom_dir.mkdir(parents=True)
    monkeypatch.setattr(sync, "ROOT", root)
    nested_path = "theorems/demo/nested.lean"
    clean_path = "theorems/demo/clean.lean"
    monkeypatch.setattr(sync, "_verified_lean_files", lambda _m: [nested_path, clean_path])
    manifest = type("Manifest", (), {"theorems_root": "theorems"})()

    # Legacy malformed SBOM: infrastructure_count placed after [infrastructure], even with backend="lean-meta-docker".
    (sbom_dir / "demo__nested.toml").write_text(
        'backend = "lean-meta-docker"\n\n[infrastructure]\n"Nat.zero" = true\ninfrastructure_count = 1\n',
        encoding="utf-8",
    )
    # Properly scoped SBOM with top-level infrastructure_count = 1.
    (sbom_dir / "demo__clean.toml").write_text(
        'backend = "lean-meta-docker"\ninfrastructure_count = 1\n\n[infrastructure]\n"Nat.zero" = true\n',
        encoding="utf-8",
    )

    candidates = sync._sbom_repair_candidates(manifest, already_synced=set())
    assert candidates == [nested_path]


def test_attribution_table_refresh_preserves_prose(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "action/scripts"))
    from attribution_sync import refresh_attribution_table

    body = """Before
<!-- rosettalean:attribution:begin -->
| Order | Contributor | Score |
|:-----:|-------------|------:|
| 1 | stale | 20 |

Notes
<!-- rosettalean:attribution:end -->
After"""
    contributors = [{"name": "A|B", "handle": "bot", "score": 100.0}]
    updated = refresh_attribution_table(body, contributors, "Group")
    assert "| 1 | A&#124;B (@bot) | 100.0 |" in updated and "stale" not in updated
    assert "**Group**" in updated and "Notes" in updated and updated.endswith("After")
    assert refresh_attribution_table(updated, contributors, "Group") == updated
    assert refresh_attribution_table("plain", contributors, "Group") == "plain"
