"""An in-process GitHub REST mock good enough for the worker end-to-end tests.

It implements the referee-bot half of spec/claim-protocol.md, the fork/branch/
contents/pull-request endpoints used for publishing, and bearer-token checking so
the tests prove the client sends the credential it was configured with.
"""

from __future__ import annotations

import base64
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(offset_seconds: float = 0.0) -> str:
    stamp = _now() + timedelta(seconds=offset_seconds)
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class MockState:
    owner: str
    repo: str
    login: str
    token: str
    clone_url: str
    base_sha: str = "base-sha-0000000000000000"
    base_branch: str = "main"
    lease_hours: float = 2.0
    tokens: dict[str, str] = field(default_factory=dict)
    issues: list[dict[str, Any]] = field(default_factory=list)
    comments: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    pulls: list[dict[str, Any]] = field(default_factory=list)
    branches: dict[str, dict[str, str]] = field(default_factory=dict)
    base_files: dict[str, str] = field(default_factory=dict)
    claimed_by: str | None = None
    next_comment_id: int = 1
    next_pull_number: int = 1
    requests: list[tuple[str, str]] = field(default_factory=list)
    auth_failures: int = 0
    blobs: dict[str, str] = field(default_factory=dict)
    trees: dict[str, dict[str, Any]] = field(default_factory=dict)
    commits: dict[str, dict[str, Any]] = field(default_factory=dict)
    refs: dict[str, str] = field(default_factory=dict)
    git_data_calls: int = 0

    def add_issue(self, *, number: int, title: str, body: str, labels: list[str]) -> dict[str, Any]:
        issue = {
            "number": number,
            "title": title,
            "body": body,
            "state": "open",
            "labels": [{"name": name} for name in labels],
            "user": {"login": "openpolymath-bot"},
            "created_at": _iso(-3600),
            "html_url": f"https://example.test/{self.owner}/{self.repo}/issues/{number}",
        }
        self.issues.append(issue)
        self.comments.setdefault(number, [])
        return issue

    def find_issue(self, number: int) -> dict[str, Any] | None:
        for issue in self.issues:
            if issue["number"] == number:
                return issue
        return None

    def labels_of(self, issue: dict[str, Any]) -> set[str]:
        return {label["name"] for label in issue["labels"]}

    def set_label(self, issue: dict[str, Any], label: str, present: bool) -> None:
        current = self.labels_of(issue)
        if present and label not in current:
            issue["labels"].append({"name": label})
        if not present:
            issue["labels"] = [entry for entry in issue["labels"] if entry["name"] != label]

    def add_comment(self, number: int, body: str, *, author: str) -> dict[str, Any]:
        comment = {
            "id": self.next_comment_id,
            "body": body,
            "user": {"login": author},
            "created_at": _iso(0.0),
            "html_url": f"https://example.test/comments/{self.next_comment_id}",
        }
        self.next_comment_id += 1
        self.comments.setdefault(number, []).append(comment)
        return comment


class _Handler(BaseHTTPRequestHandler):
    state: MockState  # injected by the server factory

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - silence access logs
        return

    # -- plumbing ----------------------------------------------------------
    def _json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):  # client went away mid-response
            return

    def _read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        token = header[len("Bearer "):] if header.startswith("Bearer ") else ""
        login = self.state.tokens.get(token)
        if login is None:
            self.state.auth_failures += 1
            self._json(401, {"message": "Bad credentials"})
            return False
        self.current_login = login
        return True

    def _route(self, method: str) -> None:
        url = urlparse(self.path)
        path = unquote(url.path)
        query = {key: value[0] for key, value in parse_qs(url.query).items()}
        self.state.requests.append((method, path))
        if path == "/user" and method == "GET":
            if not self._authorized():
                return
            self._json(200, {"login": self.current_login})
            return
        if not path.startswith("/repos/"):
            self._json(404, {"message": "not found"})
            return
        if not self._authorized():
            return
        parts = [part for part in path.split("/") if part]
        owner, repo = parts[1], parts[2]
        rest = parts[3:]
        if not rest:
            if method == "GET":
                self._json(200, {"full_name": f"{owner}/{repo}", "default_branch": self.state.base_branch})
                return
            self._json(404, {"message": "not found"})
            return
        head = rest[0]
        if head == "issues" and len(rest) >= 3 and rest[1] == "comments" and method == "PATCH":
            self._patch_comment(rest, query)
            return
        if head == "issues":
            self._issues(method, rest, query)
            return
        if head == "forks":
            if method == "POST":
                self._json(202, {"clone_url": self.state.clone_url, "full_name": f"{self.state.login}/{self.state.repo}"})
                return
            self._json(405, {"message": "method not allowed"})
            return
        if head == "git" and len(rest) >= 2:
            if rest[1] in ("ref", "refs"):
                self._git(method, rest)
                return
            if rest[1] == "blobs" and method == "POST":
                payload = self._read_body()
                content = str(payload.get("content", ""))
                blob_sha = "blob-" + str(abs(hash(content)) % 10**12)
                self.state.blobs[blob_sha] = content
                self.state.git_data_calls += 1
                self._json(201, {"sha": blob_sha})
                return
            if rest[1] == "trees" and method == "POST":
                payload = self._read_body()
                key = json.dumps(payload, sort_keys=True)
                tree_sha = "tree-" + str(abs(hash(key)) % 10**12)
                self.state.trees[tree_sha] = payload
                self.state.git_data_calls += 1
                self._json(201, {"sha": tree_sha})
                return
            if rest[1] == "commits":
                if method == "GET" and len(rest) >= 3:
                    sha = rest[2]
                    if sha in self.state.commits:
                        self._json(200, self.state.commits[sha])
                        return
                    self._json(200, {"sha": sha, "tree": {"sha": "tree-base"}, "parents": []})
                    return
                if method == "POST" and len(rest) == 2:
                    payload = self._read_body()
                    key = json.dumps(payload, sort_keys=True)
                    commit_sha = "commit-" + str(abs(hash(key)) % 10**12)
                    commit = {
                        "sha": commit_sha,
                        "message": payload.get("message", ""),
                        "tree": {"sha": payload.get("tree", "")},
                        "parents": [{"sha": parent} for parent in payload.get("parents", [])],
                        "author": payload.get("author", {}),
                    }
                    self.state.commits[commit_sha] = commit
                    self.state.git_data_calls += 1
                    self._json(201, commit)
                    return
            self._json(404, {"message": "unhandled git data route"})
        if head == "contents":
            self._contents(method, rest, query)
            return
        if head == "pulls":
            if method == "POST":
                payload = self._read_body()
                pull = {
                    "number": self.state.next_pull_number,
                    "title": payload.get("title", ""),
                    "body": payload.get("body", ""),
                    "head": payload.get("head", ""),
                    "base": payload.get("base", ""),
                    "state": "open",
                }
                self.state.next_pull_number += 1
                self.state.pulls.append(pull)
                self._json(201, pull)
                return
            self._json(200, self.state.pulls)
            return
        self._json(404, {"message": f"unhandled route {path}"})

    # -- endpoint groups ---------------------------------------------------
    def _issues(self, method: str, rest: list[str], query: dict[str, str]) -> None:
        if len(rest) == 1:
            if method != "GET":
                self._json(405, {"message": "method not allowed"})
                return
            requested = [label for label in (query.get("labels") or "").split(",") if label]
            items = []
            for issue in self.state.issues:
                if issue["state"] != query.get("state", "open") and query.get("state", "open") != "all":
                    continue
                labels = self.state.labels_of(issue)
                if requested and not all(label in labels for label in requested):
                    continue
                items.append(issue)
            self._json(200, items)
            return
        number = int(rest[1]) if len(rest) > 1 and rest[1].isdigit() else None
        if number is None:
            self._json(404, {"message": "bad issue number"})
            return
        issue = self.state.find_issue(number)
        if issue is None:
            self._json(404, {"message": "Not Found"})
            return
        if len(rest) == 2:
            if method == "GET":
                self._json(200, issue)
                return
            self._json(405, {"message": "method not allowed"})
            return
        action = rest[2]
        if action == "comments" and len(rest) >= 4 and method == "PATCH":
            comment_id = int(rest[3])
            payload = self._read_body()
            for comment in self.state.comments.get(number, []):
                if comment["id"] == comment_id:
                    comment["body"] = str(payload.get("body", comment["body"]))
                    self._json(200, comment)
                    return
            self._json(404, {"message": "comment not found"})
            return
        if action == "comments":
            if method == "GET":
                self._json(200, self.state.comments.get(number, []))
                return
            if method == "POST":
                payload = self._read_body()
                body = str(payload.get("body", ""))
                comment = self.state.add_comment(number, body, author=self.current_login)
                self._apply_protocol(issue, body, self.current_login)
                self._json(201, comment)
                return
            self._json(405, {"message": "method not allowed"})
            return
        if action == "labels" and method == "POST":
            payload = self._read_body()
            for label in payload.get("labels", []):
                self.state.set_label(issue, str(label), True)
            self._json(200, issue["labels"])
            return
        if action == "labels" and method == "DELETE" and len(rest) >= 4:
            self.state.set_label(issue, rest[3], False)
            self._json(200, issue["labels"])
            return
        self._json(404, {"message": "unhandled issue route"})

    def _apply_protocol(self, issue: dict[str, Any], body: str, login: str) -> None:
        first = body.strip().splitlines()[0].strip() if body.strip() else ""
        if first.startswith("/claim"):
            if self.state.claimed_by is None:
                self.state.claimed_by = login
                self.state.set_label(issue, "claimed", True)
                lease = _iso(self.state.lease_hours * 3600)
            else:
                lease = _iso(self.state.lease_hours * 3600)
            self.state.add_comment(
                issue["number"],
                f"/claimed-by @{self.state.claimed_by} until {lease}\n\n<!-- referee bot -->",
                author="github-actions[bot]",
            )
            return
        if first.startswith("/release"):
            previous = self.state.claimed_by
            self.state.claimed_by = None
            self.state.set_label(issue, "claimed", False)
            if previous:
                # invalidate the old lease: latest lease comment carries a past expiry
                self.state.add_comment(
                    issue["number"],
                    f"/claimed-by @{previous} until {_iso(-120)}\n\n<!-- referee bot: released -->",
                    author="github-actions[bot]",
                )
            self.state.add_comment(
                issue["number"],
                f"/release {previous or 'unknown'}\n\n<!-- referee bot -->",
                author="referee-bot",
            )
            return
        if first.startswith("/renew"):
            if self.state.claimed_by is not None:
                self.state.add_comment(
                    issue["number"],
                    f"/claimed-by @{self.state.claimed_by} until {_iso(self.state.lease_hours * 3600)}\n\n<!-- referee bot -->",
                    author="github-actions[bot]",
                )
            return

    def _patch_comment(self, rest: list[str], query: dict[str, str]) -> None:
        comment_id = int(rest[2])
        payload = self._read_body()
        for comments in self.state.comments.values():
            for comment in comments:
                if comment["id"] == comment_id:
                    comment["body"] = str(payload.get("body", comment["body"]))
                    self._json(200, comment)
                    return
        self._json(404, {"message": "comment not found"})

    def _git(self, method: str, rest: list[str]) -> None:
        if len(rest) >= 2 and rest[1] == "ref" and method == "GET":
            ref = "/".join(rest[2:])
            branch = ref.split("/", 1)[1] if "/" in ref else ref
            self._json(200, {"ref": f"refs/heads/{branch}", "object": {"sha": self.state.base_sha}})
            return
        if len(rest) >= 2 and rest[1] == "refs" and method == "POST":
            payload = self._read_body()
            ref = str(payload.get("ref", ""))
            branch = ref.split("/", 2)[2] if ref.startswith("refs/heads/") else ref
            self.state.branches.setdefault(branch, {})
            self.state.refs[branch] = str(payload.get("sha", self.state.base_sha))
            self._json(201, {"ref": ref, "object": {"sha": self.state.refs[branch]}})
            return
        if len(rest) >= 3 and rest[1] == "refs" and method == "PATCH":
            payload = self._read_body()
            branch = "/".join(rest[3:])
            self.state.refs[branch] = str(payload.get("sha", self.state.base_sha))
            self._json(200, {"ref": f"refs/heads/{branch}", "object": {"sha": self.state.refs[branch]}})
            return
        self._json(404, {"message": "unhandled git route"})

    def _contents(self, method: str, rest: list[str], query: dict[str, str]) -> None:
        path = "/".join(rest[1:])
        ref = query.get("ref") or self.state.base_branch
        files = self.state.branch_files(ref)
        if method == "GET":
            content = files.get(path)
            if content is None:
                self._json(404, {"message": "Not Found"})
                return
            self._json(
                200,
                {
                    "type": "file",
                    "encoding": "base64",
                    "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                    "sha": f"sha-{abs(hash(path)) % 10**12}",
                    "path": path,
                },
            )
            return
        if method == "PUT":
            payload = self._read_body()
            branch = str(payload.get("branch") or self.state.base_branch)
            content = base64.b64decode(str(payload.get("content", ""))).decode("utf-8")
            self.state.branches.setdefault(branch, {})[path] = content
            self._json(
                201,
                {
                    "content": {"path": path, "sha": f"sha-{abs(hash(path)) % 10**12}"},
                    "commit": {"sha": f"commit-{self.state.next_comment_id}"},
                },
            )
            return
        self._json(405, {"message": "method not allowed"})

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._route("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._route("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._route("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._route("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._route("DELETE")


class MockGitHub:
    """Context manager that runs a mock GitHub API on a random local port."""

    def __init__(
        self,
        *,
        owner: str,
        repo: str,
        login: str,
        token: str = "test-token",
        clone_url: str = "",
        base_files: dict[str, str] | None = None,
        base_sha: str = "base-sha-0000000000000000",
        lease_hours: float = 2.0,
    ) -> None:
        self.state = MockState(
            owner=owner,
            repo=repo,
            login=login,
            token=token,
            clone_url=clone_url,
            base_sha=base_sha,
            base_files=dict(base_files or {}),
            lease_hours=lease_hours,
            tokens={token: login},
        )
        handler = type("_BoundHandler", (_Handler,), {"state": self.state})
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> "MockGitHub":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def add_issue(self, *, number: int, title: str, body: str, labels: list[str] | None = None) -> None:
        self.state.add_issue(number=number, title=title, body=body, labels=list(labels or ["status:open"]))

    def register_token(self, token: str, login: str) -> None:
        self.state.tokens[token] = login

    def comments(self, number: int) -> list[dict[str, Any]]:
        return list(self.state.comments.get(number, []))

    def pulls(self) -> list[dict[str, Any]]:
        return list(self.state.pulls)

    def __enter__(self) -> "MockGitHub":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def _branch_files(self: MockState, branch: str) -> dict[str, str]:
    merged = dict(self.base_files)
    merged.update(self.branches.get(branch, {}))
    commit_sha = self.refs.get(branch)
    if commit_sha and commit_sha in self.commits:
        tree_sha = str(self.commits[commit_sha].get("tree", {}).get("sha", ""))
        tree = self.trees.get(tree_sha, {})
        for entry in tree.get("tree", []):
            path = str(entry.get("path", ""))
            blob_sha = str(entry.get("sha", ""))
            if path and blob_sha in self.blobs:
                merged[path] = self.blobs[blob_sha]
    return merged


MockState.branch_files = _branch_files  # type: ignore[attr-defined]


__all__ = ["MockGitHub"]
