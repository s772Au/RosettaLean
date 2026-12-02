"""Minimal GitHub REST client for the edge worker.

No SDK, no telemetry: every call is one `urllib` request against an injectable
transport (the tests point it at a local mock server). Mutating calls are never
retried automatically, because a duplicated `/claim` comment would corrupt the
lock timeline; reads retry with exponential backoff.
"""

from __future__ import annotations

import json
import platform
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from .config import GitHubConfig


class GitHubError(RuntimeError):
    """Raised for any GitHub API failure."""

    def __init__(self, message: str, *, status: int = 0, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class GitHubNotFound(GitHubError):
    """404 from the API (missing issue, file or repository)."""


@dataclass
class HttpResult:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    text: str = ""


Transport = Callable[[str, str, dict[str, str], bytes | None, float], HttpResult]


def urllib_transport(
    method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
) -> HttpResult:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return HttpResult(
                status=int(getattr(response, "status", 200)),
                headers={key.lower(): value for key, value in response.headers.items()},
                text=response.read().decode("utf-8", "replace"),
            )
    except urllib.error.HTTPError as exc:
        return HttpResult(
            status=int(exc.code),
            headers={key.lower(): value for key, value in exc.headers.items()} if exc.headers else {},
            text=exc.read().decode("utf-8", "replace"),
        )
    except urllib.error.URLError as exc:
        raise GitHubError(f"network error calling {url}: {exc.reason}") from exc


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    labels: tuple[str, ...]
    state: str
    author: str
    created_at: str
    html_url: str = ""

    @property
    def is_open(self) -> bool:
        return self.state == "open"


@dataclass(frozen=True)
class IssueComment:
    id: int
    body: str
    author: str
    created_at: str
    html_url: str = ""

    def first_line(self) -> str:
        return self.body.strip().splitlines()[0].strip() if self.body.strip() else ""


@dataclass(frozen=True)
class FileContent:
    path: str
    content: str
    sha: str


def _parse_time(value: str) -> datetime:
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise GitHubError(f"invalid timestamp {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class GitHubClient:
    """Thin, typed wrapper over the endpoints the worker needs."""

    def __init__(
        self,
        config: GitHubConfig,
        *,
        transport: Transport | None = None,
        timeout: float = 30.0,
        retries: int = 3,
        backoff_seconds: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        user_agent: str | None = None,
    ) -> None:
        self.config = config
        self.transport = transport or urllib_transport
        self.timeout = timeout
        self.retries = retries
        self.backoff_seconds = backoff_seconds
        self._sleep = sleep
        self.user_agent = user_agent or (
            f"rosettalean-worker/0.1.0 ({platform.system().lower()} {platform.machine()})"
        )

    # -- plumbing ----------------------------------------------------------
    def _headers(self, *, authenticated: bool = True) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": self.user_agent,
        }
        if authenticated and self.config.token:
            headers["Authorization"] = f"Bearer {self.config.token}"
        return headers

    def _url(self, path: str, params: dict[str, Any] | None = None) -> str:
        base = self.config.api.rstrip("/")
        if not path.startswith("/"):
            path = "/" + path
        url = base + path
        if params:
            clean = {key: value for key, value in params.items() if value is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean, doseq=True)
        return url

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        expect: tuple[int, ...] = (200, 201, 204),
        retry: bool | None = None,
        authenticated: bool = True,
    ) -> Any:
        retry_allowed = method.upper() == "GET" if retry is None else retry
        url = self._url(path, params)
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = self._headers(authenticated=authenticated)
        if body is not None:
            headers["Content-Type"] = "application/json"
        last_error = "no attempt"
        for attempt in range(self.retries + 1 if retry_allowed else 1):
            try:
                result = self.transport(method.upper(), url, headers, body, self.timeout)
            except GitHubError:
                raise
            if result.status in expect:
                if result.status == 204 or not result.text.strip():
                    return {}
                try:
                    return json.loads(result.text)
                except json.JSONDecodeError as exc:
                    raise GitHubError(f"invalid JSON from {url}: {exc}", status=result.status) from exc
            if result.status == 404:
                raise GitHubNotFound(f"404 Not Found: {method} {url}", status=404, body=result.text[:2000])
            last_error = f"HTTP {result.status}: {result.text[:500]}"
            retryable = result.status in (403, 429, 500, 502, 503, 504)
            if result.status in (403, 429) and result.headers.get("x-ratelimit-remaining") == "0":
                reset = result.headers.get("x-ratelimit-reset")
                if reset and reset.isdigit():
                    wait = min(60.0, max(1.0, int(reset) - time.time()))
                    self._sleep(wait)
            if (attempt < self.retries) and retry_allowed and retryable:
                self._sleep(self.backoff_seconds * (2 ** attempt))
                continue
            break
        raise GitHubError(f"{method} {url} failed: {last_error}", status=0)

    def _paginate(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        limit: int = 100,
        per_page: int = 50,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        while len(items) < limit:
            batch = self._request(
                "GET",
                path,
                params={**(params or {}), "per_page": per_page, "page": page},
            )
            if not isinstance(batch, list) or not batch:
                break
            items.extend(batch)
            if len(batch) < per_page:
                break
            page += 1
        return items[:limit]

    # -- identity / repository ---------------------------------------------
    def get_authenticated_user(self) -> dict[str, Any]:
        return self._request("GET", "/user")

    def get_authenticated_login(self) -> str:
        return str(self.get_authenticated_user().get("login", ""))

    def get_repository(self, owner: str | None = None, name: str | None = None) -> dict[str, Any]:
        owner = owner or ""
        name = name or ""
        if not owner or not name:
            raise GitHubError("repository owner/name are required")
        return self._request("GET", f"/repos/{owner}/{name}")

    def get_branch_sha(self, owner: str, repo: str, branch: str) -> str:
        data = self._request("GET", f"/repos/{owner}/{repo}/git/ref/heads/{branch}")
        obj = data.get("object", {}) if isinstance(data, dict) else {}
        sha = str(obj.get("sha", ""))
        if not sha:
            raise GitHubError(f"cannot resolve branch {branch!r} in {owner}/{repo}")
        return sha

    def create_fork(self, owner: str, repo: str, *, organization: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if organization:
            payload["organization"] = organization
        return self._request(
            "POST",
            f"/repos/{owner}/{repo}/forks",
            payload=payload,
            expect=(200, 201, 202),
        )

    def create_branch(self, owner: str, repo: str, branch: str, sha: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/repos/{owner}/{repo}/git/refs",
            payload={"ref": f"refs/heads/{branch}", "sha": sha},
            expect=(201, 200),
        )

    def get_file(self, owner: str, repo: str, path: str, ref: str | None = None) -> FileContent | None:
        try:
            data = self._request(
                "GET",
                f"/repos/{owner}/{repo}/contents/{urllib.parse.quote(path)}",
                params={"ref": ref} if ref else None,
            )
        except GitHubNotFound:
            return None
        if not isinstance(data, dict) or data.get("type") != "file":
            return None
        import base64

        content = str(data.get("content", ""))
        try:
            decoded = base64.b64decode(content.replace("\n", "")).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise GitHubError(f"cannot decode contents of {path!r}: {exc}") from exc
        return FileContent(path=path, content=decoded, sha=str(data.get("sha", "")))

    def put_file(
        self,
        owner: str,
        repo: str,
        path: str,
        content: str,
        message: str,
        branch: str,
        *,
        sha: str | None = None,
        author_name: str | None = None,
        author_email: str | None = None,
    ) -> dict[str, Any]:
        import base64

        payload: dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "branch": branch,
        }
        if sha:
            payload["sha"] = sha
        if author_name and author_email:
            payload["committer"] = {"name": author_name, "email": author_email}
            payload["author"] = {"name": author_name, "email": author_email}
        return self._request(
            "PUT",
            f"/repos/{owner}/{repo}/contents/{urllib.parse.quote(path)}",
            payload=payload,
            expect=(200, 201),
        )

    def create_pull_request(
        self,
        owner: str,
        repo: str,
        *,
        title: str,
        head: str,
        base: str,
        body: str = "",
        draft: bool = False,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls",
            payload={"title": title, "head": head, "base": base, "body": body, "draft": draft},
            expect=(201, 200),
        )

    # -- issues ------------------------------------------------------------
    def list_open_issues(
        self,
        owner: str,
        repo: str,
        *,
        labels: list[str] | None = None,
        exclude_labels: list[str] | None = None,
        limit: int = 50,
    ) -> list[Issue]:
        raw = self._paginate(
            f"/repos/{owner}/{repo}/issues",
            params={"state": "open", "labels": ",".join(labels) if labels else None},
            limit=max(limit * 2, 20),
        )
        issues: list[Issue] = []
        excluded = {label.casefold() for label in (exclude_labels or [])}
        for item in raw:
            if "pull_request" in item:
                continue
            labels_found = tuple(str(label.get("name", "")) for label in item.get("labels", []))
            if excluded and any(label.casefold() in excluded for label in labels_found):
                continue
            issues.append(
                Issue(
                    number=int(item.get("number", 0)),
                    title=str(item.get("title", "")),
                    body=str(item.get("body") or ""),
                    labels=labels_found,
                    state=str(item.get("state", "")),
                    author=str((item.get("user") or {}).get("login", "")),
                    created_at=str(item.get("created_at", "")),
                    html_url=str(item.get("html_url", "")),
                )
            )
            if len(issues) >= limit:
                break
        return issues

    def get_issue(self, owner: str, repo: str, number: int) -> Issue:
        item = self._request("GET", f"/repos/{owner}/{repo}/issues/{number}")
        return Issue(
            number=int(item.get("number", number)),
            title=str(item.get("title", "")),
            body=str(item.get("body") or ""),
            labels=tuple(str(label.get("name", "")) for label in item.get("labels", [])),
            state=str(item.get("state", "")),
            author=str((item.get("user") or {}).get("login", "")),
            created_at=str(item.get("created_at", "")),
            html_url=str(item.get("html_url", "")),
        )

    def list_comments(self, owner: str, repo: str, number: int, *, limit: int = 200) -> list[IssueComment]:
        raw = self._paginate(f"/repos/{owner}/{repo}/issues/{number}/comments", limit=limit, per_page=100)
        return [
            IssueComment(
                id=int(item.get("id", 0)),
                body=str(item.get("body") or ""),
                author=str((item.get("user") or {}).get("login", "")),
                created_at=str(item.get("created_at", "")),
                html_url=str(item.get("html_url", "")),
            )
            for item in raw
        ]

    def create_comment(self, owner: str, repo: str, number: int, body: str) -> IssueComment:
        item = self._request("POST", f"/repos/{owner}/{repo}/issues/{number}/comments", payload={"body": body})
        return IssueComment(
            id=int(item.get("id", 0)),
            body=str(item.get("body") or body),
            author=str((item.get("user") or {}).get("login", "")),
            created_at=str(item.get("created_at", "")),
            html_url=str(item.get("html_url", "")),
        )

    def update_comment(self, owner: str, repo: str, comment_id: int, body: str) -> dict[str, Any]:
        return self._request(
            "PATCH",
            f"/repos/{owner}/{repo}/issues/comments/{comment_id}",
            payload={"body": body},
            expect=(200,),
        )

    def add_labels(self, owner: str, repo: str, number: int, labels: list[str]) -> list[str]:
        data = self._request(
            "POST",
            f"/repos/{owner}/{repo}/issues/{number}/labels",
            payload={"labels": list(labels)},
            expect=(200, 201),
        )
        return [str(item.get("name", "")) for item in data] if isinstance(data, list) else []

    def remove_label(self, owner: str, repo: str, number: int, label: str) -> None:
        try:
            self._request("DELETE", f"/repos/{owner}/{repo}/issues/{number}/labels/{urllib.parse.quote(label)}", expect=(200, 204))
        except GitHubNotFound:
            return None

    def get_commit(self, owner: str, repo: str, sha: str) -> dict[str, Any]:
        return self._request("GET", f"/repos/{owner}/{repo}/commits/{sha}")


__all__ = [
    "FileContent",
    "GitHubClient",
    "GitHubError",
    "GitHubNotFound",
    "HttpResult",
    "Issue",
    "IssueComment",
    "Transport",
    "urllib_transport",
]
