"""Worker configuration, GitHub client and the claim protocol."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from rosettalean_worker.claims import (
    CLAIM_LINE_RE,
    ClaimCoordinator,
    ClaimGranted,
    ClaimLost,
    LEASE_RE,
    _comment_time,
)
from rosettalean_worker.config import (
    ConfigError,
    GitHubConfig,
    IdentitySettings,
    RepositoryConfig,
    TranslatorSettings,
    WorkerConfig,
    WorkerSettings,
)
from rosettalean_worker.github import GitHubClient, GitHubError, GitHubNotFound, HttpResult, IssueComment

from mock_github import MockGitHub


def test_config_roundtrip(tmp_path) -> None:
    path = tmp_path / "worker.toml"
    config = WorkerConfig(
        github=GitHubConfig(token="secret-token", api="https://api.github.com", login="alice", fork_owner="alice"),
        repository=RepositoryConfig(owner="OpenPolymath", name="openpolymath", default_branch="main"),
        translator=TranslatorSettings(base_url="https://llm.test/v1", api_key="llm-key",
                                      reasoning_model="r", execution_model="e"),
        identity=IdentitySettings(name="Ada", email="ada@example.com"),
        worker=WorkerSettings(poll_interval_seconds=2, poll_timeout_seconds=5, verifier_backend="local"),
    )
    saved = config.save(path)
    assert saved == path
    loaded = WorkerConfig.load(path, env={})
    assert loaded.github.token == "secret-token"
    assert loaded.repository.slug == "OpenPolymath/openpolymath"
    assert loaded.translator.execution_model == "e"
    assert loaded.worker.poll_interval_seconds == 2
    assert loaded.identity.email == "ada@example.com"


def test_config_env_overrides(tmp_path) -> None:
    path = tmp_path / "worker.toml"
    WorkerConfig(github=GitHubConfig(token="file-token", login="alice"),
                 repository=RepositoryConfig(owner="o", name="n"),
                 translator=TranslatorSettings(execution_model="file-model")).save(path)
    loaded = WorkerConfig.load(
        path,
        env={
            "ROSETTALEAN_GITHUB_TOKEN": "env-token",
            "ROSETTALEAN_LOGIN": "bob",
            "ROSETTALEAN_EXECUTION_MODEL": "env-model",
            "ROSETTALEAN_REPO_OWNER": "env-owner",
        },
    )
    assert loaded.github.token == "env-token"
    assert loaded.github.login == "bob"
    assert loaded.github.fork_owner == "bob"
    assert loaded.translator.execution_model == "env-model"
    assert loaded.repository.owner == "env-owner"


def test_config_redaction_never_leaks_secrets(tmp_path) -> None:
    config = WorkerConfig(
        github=GitHubConfig(token="ghp_supersecret", login="alice"),
        repository=RepositoryConfig(owner="o", name="n"),
        translator=TranslatorSettings(api_key="sk_supersecret"),
    )
    dumped = json.dumps(config.redacted())
    assert "ghp_supersecret" not in dumped
    assert "sk_supersecret" not in dumped
    assert config.redacted()["github"]["token"] == "***"


def test_config_validation_reports_missing_fields(tmp_path) -> None:
    config = WorkerConfig()
    with pytest.raises(ConfigError, match="github.token"):
        config.validate(require_translator=False)
    config.github.token = "t"
    config.github.login = "alice"
    with pytest.raises(ConfigError, match="repository.owner/name"):
        config.validate(require_translator=False)
    config.repository.owner = "OpenPolymath"
    config.repository.name = "openpolymath"
    config.validate(require_translator=False)
    assert config.github.fork_owner == "alice"
    with pytest.raises(ConfigError, match="translator.execution_model"):
        config.validate(require_translator=True)


def test_config_search_order(tmp_path, monkeypatch) -> None:
    repo_toml = tmp_path / "repo" / ".rosettalean" / "worker.toml"
    repo_toml.parent.mkdir(parents=True)
    repo_toml.write_text("", encoding="utf-8")
    monkeypatch.delenv("ROSETTALEAN_WORKER_CONFIG", raising=False)
    assert WorkerConfig.find(tmp_path / "repo") == repo_toml
    override = tmp_path / "override.toml"
    override.write_text("", encoding="utf-8")
    monkeypatch.setenv("ROSETTALEAN_WORKER_CONFIG", str(override))
    assert WorkerConfig.find(tmp_path / "repo") == override


def test_config_saved_with_private_permissions(tmp_path) -> None:
    import os
    import sys

    config = WorkerConfig(github=GitHubConfig(token="t"), repository=RepositoryConfig(owner="o", name="n"))
    path = config.save(tmp_path / "worker.toml")
    if sys.platform != "win32":
        assert (os.stat(path).st_mode & 0o077) == 0


@pytest.fixture()
def mock_server():
    with MockGitHub(owner="OpenPolymath", repo="openpolymath", login="alice", token="test-token") as server:
        server.add_issue(number=1, title="Euclid", body="body")
        yield server


def client_for(server: MockGitHub, token: str = "test-token") -> GitHubClient:
    return GitHubClient(GitHubConfig(token=token, api=server.base_url, login="alice"))


def test_client_authenticates_and_lists_issues(mock_server) -> None:
    client = client_for(mock_server)
    assert client.get_authenticated_login() == "alice"
    issues = client.list_open_issues("OpenPolymath", "openpolymath", labels=["status:open"])
    assert [issue.number for issue in issues] == [1]
    assert issues[0].labels == ("status:open",)


def test_client_rejects_bad_token(mock_server) -> None:
    client = client_for(mock_server, token="wrong")
    with pytest.raises(GitHubError, match="401"):
        client.get_authenticated_login()


def test_client_comments_and_updates(mock_server) -> None:
    client = client_for(mock_server)
    created = client.create_comment("OpenPolymath", "openpolymath", 1, "hello")
    assert created.id > 0
    comments = client.list_comments("OpenPolymath", "openpolymath", 1)
    assert comments[-1].body.startswith("hello")
    client.update_comment("OpenPolymath", "openpolymath", created.id, "edited")
    comments = client.list_comments("OpenPolymath", "openpolymath", 1)
    assert comments[-1].body == "edited"


def test_client_contents_and_pulls(mock_server) -> None:
    client = client_for(mock_server)
    client.create_fork("OpenPolymath", "openpolymath")
    sha = client.get_branch_sha("OpenPolymath", "openpolymath", "main")
    assert sha
    client.create_branch("alice", "openpolymath", "feature", sha)
    assert client.get_file("alice", "openpolymath", "missing.lean") is None
    client.put_file("alice", "openpolymath", "theorems/x/y.lean", "theorem y : True := trivial\n",
                    "add y", "feature")
    stored = client.get_file("alice", "openpolymath", "theorems/x/y.lean", ref="feature")
    assert stored is not None
    assert "theorem y" in stored.content
    pull = client.create_pull_request(
        "OpenPolymath", "openpolymath", title="t", head="alice:feature", base="main", body="Closes #1"
    )
    assert pull["number"] == 1


def test_claim_first_worker_wins(mock_server) -> None:
    client = client_for(mock_server)
    coordinator = ClaimCoordinator(
        client,
        owner="OpenPolymath",
        repo="openpolymath",
        login="alice",
        worker_id="worker-alice",
        poll_interval_seconds=0.0,
        poll_timeout_seconds=5.0,
        sleep=lambda _: None,
    )
    outcome = coordinator.claim(1)
    assert isinstance(outcome, ClaimGranted)
    assert outcome.mode == "bot"
    assert outcome.lease_until > datetime.now(timezone.utc)
    assert "claimed" in {label["name"] for label in mock_server.state.find_issue(1)["labels"]}


def test_claim_second_worker_loses(mock_server) -> None:
    client = client_for(mock_server)
    mock_server.register_token("bob-token", "bob")
    bob_client = GitHubClient(GitHubConfig(token="bob-token", api=mock_server.base_url, login="bob"))
    first = ClaimCoordinator(client, owner="OpenPolymath", repo="openpolymath", login="alice",
                             worker_id="w1", poll_interval_seconds=0.0, poll_timeout_seconds=5.0,
                             sleep=lambda _: None)
    assert isinstance(first.claim(1), ClaimGranted)
    second = ClaimCoordinator(bob_client, owner="OpenPolymath", repo="openpolymath", login="bob",
                              worker_id="w2", poll_interval_seconds=0.0, poll_timeout_seconds=5.0,
                              sleep=lambda _: None)
    outcome = second.claim(1)
    assert isinstance(outcome, ClaimLost)
    assert outcome.competitor == "alice"


def test_claim_after_release_is_granted(mock_server) -> None:
    client = client_for(mock_server)
    mock_server.register_token("bob-token", "bob")
    bob_client = GitHubClient(GitHubConfig(token="bob-token", api=mock_server.base_url, login="bob"))
    alice = ClaimCoordinator(client, owner="OpenPolymath", repo="openpolymath", login="alice",
                             worker_id="w1", poll_interval_seconds=0.0, poll_timeout_seconds=5.0,
                             sleep=lambda _: None)
    alice.claim(1)
    alice.release(1)
    bob = ClaimCoordinator(bob_client, owner="OpenPolymath", repo="openpolymath", login="bob",
                           worker_id="w2", poll_interval_seconds=0.0, poll_timeout_seconds=5.0,
                           sleep=lambda _: None)
    outcome = bob.claim(1)
    assert isinstance(outcome, ClaimGranted)


def test_deterministic_claim_parsing_without_bot() -> None:
    comments = [
        IssueComment(id=1, body="/claim abc123", author="alice", created_at="2026-01-01T00:00:05Z"),
        IssueComment(id=2, body="/claim def456", author="bob", created_at="2026-01-01T00:00:01Z"),
    ]
    now = datetime(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc)
    active = ClaimCoordinator._active_claims(comments, now=now)
    assert len(active) == 2
    earliest = min(active, key=lambda comment: (_comment_time(comment), comment.id))
    assert earliest.author == "bob"


def test_deterministic_claim_respects_release() -> None:
    comments = [
        IssueComment(id=1, body="/claim abc", author="alice", created_at="2026-01-01T00:00:01Z"),
        IssueComment(id=2, body="/release abc", author="alice", created_at="2026-01-01T00:00:02Z"),
        IssueComment(id=3, body="/claim def", author="bob", created_at="2026-01-01T00:00:03Z"),
    ]
    now = datetime(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc)
    active = ClaimCoordinator._active_claims(comments, now=now)
    assert [comment.author for comment in active] == ["bob"]


def test_bot_lease_parser_picks_latest() -> None:
    comments = [
        IssueComment(id=1, body="/claimed-by @alice until 2026-01-01T10:00:00Z", author="bot",
                     created_at="2026-01-01T00:00:00Z"),
        IssueComment(id=2, body="/claimed-by @bob until 2026-01-01T12:00:00Z", author="bot",
                     created_at="2026-01-01T00:00:01Z"),
    ]
    assert ClaimCoordinator._latest_bot_lease(comments, trusted_bots={"bot"}) == (
        "bob",
        datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )
    assert LEASE_RE.search(comments[0].body) is not None
    assert CLAIM_LINE_RE.match("/claim w1") is not None


def test_claim_timeout_when_comment_never_appears() -> None:
    class GhostClient:
        def list_comments(self, owner, repo, number):
            return []

        def create_comment(self, owner, repo, number, body):
            return type("C", (), {"id": 99, "body": body, "author": "alice", "created_at": "x"})()

    coordinator = ClaimCoordinator(
        GhostClient(), owner="o", repo="r", login="alice", worker_id="w",
        poll_interval_seconds=0.0, poll_timeout_seconds=0.0, sleep=lambda _: None,
    )
    from rosettalean_worker.claims import ClaimTimeout

    assert isinstance(coordinator.claim(1), ClaimTimeout)


def test_expired_claim_does_not_deadlock_the_issue() -> None:
    # A worker died 72 hours ago: its /claim is older than the lease TTL and must
    # no longer block new claims.
    stale = IssueComment(id=1, body="/claim dead", author="ghost", created_at="2026-01-01T00:00:00Z")
    now = datetime(2026, 1, 4, 0, 0, 10, tzinfo=timezone.utc)
    assert ClaimCoordinator._active_claims([stale], now=now) == []


def test_release_in_the_same_second_revokes_an_earlier_claim() -> None:
    comments = [
        IssueComment(id=1, body="/claim abc", author="alice", created_at="2026-01-01T00:00:00Z"),
        IssueComment(id=2, body="/release abc", author="alice", created_at="2026-01-01T00:00:00Z"),
    ]
    now = datetime(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc)
    assert ClaimCoordinator._active_claims(comments, now=now) == []


def test_a_later_claim_wins_a_same_second_release_race() -> None:
    comments = [
        IssueComment(id=1, body="/claim abc", author="alice", created_at="2026-01-01T00:00:00Z"),
        IssueComment(id=2, body="/release abc", author="alice", created_at="2026-01-01T00:00:00Z"),
        IssueComment(id=3, body="/claim def", author="bob", created_at="2026-01-01T00:00:00Z"),
    ]
    now = datetime(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc)
    active = ClaimCoordinator._active_claims(comments, now=now)
    assert [comment.author for comment in active] == ["bob"]


def test_renew_does_not_post_a_second_claim(mock_server) -> None:
    client = client_for(mock_server)
    coordinator = ClaimCoordinator(
        client,
        owner="OpenPolymath",
        repo="openpolymath",
        login="alice",
        worker_id="worker-alice",
        poll_interval_seconds=0.0,
        poll_timeout_seconds=5.0,
        sleep=lambda _: None,
    )
    assert isinstance(coordinator.claim(1), ClaimGranted)
    renew = coordinator.renew(1)
    assert isinstance(renew, ClaimGranted)
    bodies = [comment["body"] for comment in mock_server.comments(1)]
    claim_count = sum(1 for body in bodies if body.startswith("/claim "))
    assert claim_count == 1
    assert any(body.startswith("/renew ") for body in bodies)


def test_renewal_survives_a_competing_claim(mock_server) -> None:
    client = client_for(mock_server)
    mock_server.register_token("bob-token", "bob")
    bob_client = GitHubClient(GitHubConfig(token="bob-token", api=mock_server.base_url, login="bob"))
    alice = ClaimCoordinator(client, owner="OpenPolymath", repo="openpolymath", login="alice",
                             worker_id="w1", poll_interval_seconds=0.0, poll_timeout_seconds=5.0,
                             sleep=lambda _: None)
    assert isinstance(alice.claim(1), ClaimGranted)
    bob = ClaimCoordinator(bob_client, owner="OpenPolymath", repo="openpolymath", login="bob",
                           worker_id="w2", poll_interval_seconds=0.0, poll_timeout_seconds=5.0,
                           sleep=lambda _: None)
    assert isinstance(bob.claim(1), ClaimLost)
    assert isinstance(alice.renew(1), ClaimGranted)


def test_loopback_transport_bypasses_system_http_proxy(mock_server, monkeypatch) -> None:
    from rosettalean_worker.github import urllib_transport

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    result = urllib_transport(
        "GET",
        mock_server.base_url + "/user",
        {"Authorization": "Bearer test-token", "Accept": "application/vnd.github+json"},
        None,
        5.0,
    )
    assert result.status == 200


def test_forged_lease_from_untrusted_author_is_ignored() -> None:
    comments = [
        IssueComment(id=1, body="/claimed-by @mallory until 2026-01-01T10:00:00Z",
                     author="mallory", created_at="2026-01-01T00:00:00Z"),
        IssueComment(id=2, body="/claimed-by @bob until 2026-01-01T12:00:00Z",
                     author="github-actions[bot]", created_at="2026-01-01T00:00:01Z"),
    ]
    assert ClaimCoordinator._latest_bot_lease(comments) == (
        "bob",
        datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
    )
    forged_only = [comments[0]]
    assert ClaimCoordinator._latest_bot_lease(forged_only) is None


def test_release_by_a_passer_by_cannot_clear_another_workers_claim() -> None:
    comments = [
        IssueComment(id=1, body="/claim alice-id", author="alice", created_at="2026-01-01T00:00:01Z"),
        IssueComment(id=2, body="/claim bob-id", author="bob", created_at="2026-01-01T00:00:02Z"),
        IssueComment(id=3, body="/release alice-id", author="mallory", created_at="2026-01-01T00:00:03Z"),
    ]
    now = datetime(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc)
    active = ClaimCoordinator._active_claims(comments, now=now)
    assert sorted(comment.author for comment in active) == ["alice", "bob"]
    # The real holder can still release their own claim.
    holder_release = IssueComment(
        id=4, body="/release alice-id", author="alice", created_at="2026-01-01T00:00:04Z"
    )
    active = ClaimCoordinator._active_claims(comments + [holder_release], now=now)
    assert sorted(comment.author for comment in active) == ["bob"]


def test_list_open_issues_paginates_past_one_hundred_entries() -> None:
    from rosettalean_worker.github import GitHubClient, HttpResult

    calls: list[str] = []

    def transport(method, url, headers, body, timeout):
        calls.append(url)
        page = "page=1" in url
        if page:
            items = [
                {
                    "number": index,
                    "title": f"issue {index}",
                    "body": "body",
                    "labels": [{"name": "status:open"}],
                    "state": "open",
                    "user": {"login": "openpolymath-bot"},
                    "created_at": "2026-01-01T00:00:00Z",
                }
                for index in range(100)
            ]
        else:
            items = [
                {
                    "number": index,
                    "title": f"issue {index}",
                    "body": "body",
                    "labels": [{"name": "status:open"}],
                    "state": "open",
                    "user": {"login": "openpolymath-bot"},
                    "created_at": "2026-01-01T00:00:00Z",
                }
                for index in range(100, 105)
            ]
        return HttpResult(200, {}, json.dumps(items))

    client = GitHubClient(
        GitHubConfig(token="token", api="http://mock.invalid", login="alice"),
        transport=transport,
    )
    issues = client.list_open_issues("OpenPolymath", "openpolymath", limit=10**9)
    assert len(issues) == 105
    assert len(calls) == 2


def test_get_issue_distinguishes_pull_requests() -> None:
    def transport(method, url, headers, body, timeout):
        if url.endswith("/issues/1"):
            return HttpResult(
                200,
                {},
                json.dumps(
                    {
                        "number": 1,
                        "title": "Real issue",
                        "body": "",
                        "labels": [],
                        "state": "closed",
                        "user": {"login": "alice"},
                        "created_at": "2026-01-01T00:00:00Z",
                    }
                ),
            )
        return HttpResult(
            200,
            {},
            json.dumps(
                {
                    "number": 2,
                    "title": "A pull request",
                    "body": "",
                    "labels": [],
                    "state": "closed",
                    "user": {"login": "bob"},
                    "created_at": "2026-01-01T00:00:00Z",
                    "pull_request": {"url": "https://api.github.com/repos/o/r/pulls/2"},
                }
            ),
        )

    client = GitHubClient(
        GitHubConfig(token="token", api="http://mock.invalid", login="alice"),
        transport=transport,
    )
    assert client.get_issue("o", "r", 1).is_pull_request is False
    assert client.get_issue("o", "r", 2).is_pull_request is True
