"""Contract v1.0 mode `claim`: the `/claim`, `/renew` and `/release` referee bot.

Triggered by an `issue_comment` event, this script parses the comment body and
acts as the referee bot of spec/claim-protocol.md:

* `/claim <worker-id>` grants at most one lease per issue: it adds the claimed
  label and posts `/claimed-by @<login> until <ISO-8601 UTC>`;
* `/renew <worker-id> [until <ISO-8601 UTC>]` extends the lease of its current
  holder only: it keeps the claimed label and posts a fresh `/claimed-by` lease
  for the same holder with a new expiry (it never posts a second `/claim`);
* `/release <worker-id>` removes the label and invalidates the lease, but only
  when the comment author is the current lease holder;
* a claimant that already holds `[claims].max_active_claims_per_user` unexpired
  leases is refused (a refusal comment is posted and the step fails, and the
  claimed label is never added).

Only `/claimed-by @login until <ISO-8601 UTC>` comments authored by a login in
`[claims].trusted_claim_bots` (default `["github-actions[bot]"]`) are leases.
A `/claimed-by` comment written by any other account is a *forged* lease: it is
ignored by claim, renew, release and claim-gc, so an attacker cannot fake a
lease (to block the true holder) or release somebody else's claim by writing a
comment on the issue.

Issue listings are paginated to the last page (the previous 100-issue cap
truncated the `max_active_claims_per_user` accounting on busy repositories), and
comment timelines are read to the last page as well so the newest lease cannot
hide behind the comment-read cap.

Every mutation is a single POST/DELETE against the REST API with bearer
authentication. There is no retry on writes (a duplicated lease comment would
corrupt the lock timeline), and every error path exits non-zero so the workflow
fails closed.
"""

from __future__ import annotations

import os
import re
import sys
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any

from rosettalean_worker.config import GitHubConfig
from rosettalean_worker.github import GitHubClient, GitHubError, GitHubNotFound, Issue, IssueComment

from common import load_manifest, summary, write_json

DEFAULT_TRUSTED_CLAIM_BOTS = ["github-actions[bot]"]
# The worker GitHubClient walks pages until a short page; the helper limits are
# `int`. `sys.maxsize` is therefore "unbounded" and keeps the client's own
# page loop authoritative instead of a local item cap.
UNBOUNDED = sys.maxsize
CLAIM_LINE_RE = re.compile(r"^/claim\s+(\S+)\s*$")
RELEASE_LINE_RE = re.compile(r"^/release\s+(\S+)\s*$")
RENEW_LINE_RE = re.compile(r"^/renew\s+(\S+)\s*$")
RENEW_UNTIL_RE = re.compile(r"^/renew\s+(\S+)\s+until\s+([0-9T:\-+Z.]+)\s*$")
RENEW_LEGACY_UNTIL_RE = re.compile(r"^/renew\s+(\S+)\s+([0-9T:\-+Z.]+)\s*$")
LEASE_RE = re.compile(
    r"^/claimed-by @([A-Za-z0-9_.-]+) until ([0-9T:\-+Z.]+)\s*$",
    re.MULTILINE,
)
MALFORMED_LEASE_RE = re.compile(
    r"^/claimed-by(?:\s+@([A-Za-z0-9_.-]+))?(?:\s+until\s+.*)?$",
    re.MULTILINE,
)
BOT_MARKER = "<!-- rosettalean referee bot -->"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime | None:
    text = (value or "").strip().replace("Z", "+00:00")
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def first_line(body: str) -> str:
    stripped = (body or "").strip()
    return stripped.splitlines()[0].strip() if stripped else ""


def trusted_claim_bots(manifest: Any) -> list[str]:
    """The `[claims].trusted_claim_bots` allow-list (default `github-actions[bot]`).

    Read straight off `manifest.raw` so the referee and the GC agree on the same
    protocol contract even when an older wheel without the typed accessor is
    installed. An empty or malformed allow-list falls back to the default: a
    repository must never end up trusting *everybody* by accident.
    """
    raw = getattr(manifest, "raw", None)
    claims = raw.get("claims") if isinstance(raw, dict) else None
    configured: Any = (
        claims.get("trusted_claim_bots", DEFAULT_TRUSTED_CLAIM_BOTS)
        if isinstance(claims, dict)
        else DEFAULT_TRUSTED_CLAIM_BOTS
    )
    if isinstance(configured, str):
        configured = [configured]
    if not isinstance(configured, (list, tuple)):
        configured = DEFAULT_TRUSTED_CLAIM_BOTS
    bots = [str(bot).strip() for bot in configured if str(bot).strip()]
    return bots or list(DEFAULT_TRUSTED_CLAIM_BOTS)


def trusted_set(bots: list[str]) -> set[str]:
    return {bot.casefold() for bot in bots}


def comment_author(comment: IssueComment) -> str:
    return (getattr(comment, "author", "") or "").strip()


def is_trusted_author(comment: IssueComment, trusted: set[str]) -> bool:
    return comment_author(comment).casefold() in trusted


def parse_renew(command_line: str) -> tuple[str, str | None] | None:
    """Parse `/renew <worker-id> [until <ISO>]` (the bare ISO form is legacy)."""
    for pattern in (RENEW_UNTIL_RE, RENEW_LEGACY_UNTIL_RE):
        match = pattern.match(command_line)
        if match is not None:
            return match.group(1), match.group(2)
    match = RENEW_LINE_RE.match(command_line)
    if match is not None:
        return match.group(1), None
    return None


def latest_lease(
    comments: list[IssueComment], trusted: set[str]
) -> tuple[str, datetime, IssueComment] | None:
    """Newest **trusted** `/claimed-by @login until ISO` lease (ordering by id).

    Comments authored by anyone outside `trusted_claim_bots` are forged and are
    skipped, no matter what their body looks like.
    """
    best: tuple[str, datetime, IssueComment] | None = None
    for comment in comments:
        if not is_trusted_author(comment, trusted):
            continue
        match = LEASE_RE.search(comment.body or "")
        if match is None:
            continue
        until = parse_iso(match.group(2))
        if until is None:
            continue
        if best is None or comment.id > best[2].id:
            best = (match.group(1), until, comment)
    return best


def forged_lease_count(comments: list[IssueComment], trusted: set[str]) -> int:
    """Count `/claimed-by` comments by untrusted authors (evidence for the report)."""
    count = 0
    for comment in comments:
        if is_trusted_author(comment, trusted):
            continue
        body = comment.body or ""
        if LEASE_RE.search(body) is not None or MALFORMED_LEASE_RE.search(body) is not None:
            count += 1
    return count


def list_comments(client: GitHubClient, owner: str, name: str, number: int) -> list[IssueComment]:
    """Read the whole comment timeline (no 200-comment truncation)."""
    return client.list_comments(owner, name, number, limit=UNBOUNDED)


def list_claimed_issues(
    client: GitHubClient, owner: str, name: str, claim_label: str
) -> list[Issue]:
    """Read every open claimed issue: full pagination, no 100-item cap (P1-3)."""
    return client.list_open_issues(owner, name, labels=[claim_label], limit=UNBOUNDED)


def _finish(report: dict[str, Any], code: int) -> int:
    report["ok"] = code == 0
    path = write_json("claim.json", report)
    label = report.get("label") or ""
    lines = [
        "### RosettaLean claim referee",
        "",
        f"* command: {report.get('command') or '(none)'}",
        f"* issue: {report.get('issue') if report.get('issue') is not None else '(none)'}",
        f"* author: {report.get('author') or '(none)'}",
        f"* outcome: {report.get('outcome')}",
        f"* claimed label: {label or '(unknown)'}",
        f"* active leases for author: {report.get('active_leases', 0)}"
        f" / limit {report.get('max_active_claims', 'n/a')}",
        f"* trusted lease bots: {', '.join(report.get('trusted_claim_bots') or []) or '(none)'}",
    ]
    if report.get("lease_until"):
        lines.append(f"* lease until: {report['lease_until']}")
    if report.get("renewed_from"):
        lines.append(f"* renewed from: {report['renewed_from']}")
    if report.get("ignored_forged_leases"):
        lines.append(f"* forged /claimed-by comments ignored: {report['ignored_forged_leases']}")
    for warning in report.get("warnings") or []:
        lines.append(f"* warning: {warning}")
    for message in report.get("errors") or []:
        lines.append(f"* error: {message}")
    lines.append("")
    lines.append(f"* report: {path}")
    summary("\n".join(lines))
    for message in report.get("errors") or []:
        print(f"::error::{message}")
    print(f"claim referee outcome: {report.get('outcome')} (issue {report.get('issue')})")
    return code


def _failure(report: dict[str, Any], message: str, outcome: str = "error") -> int:
    report.setdefault("errors", []).append(message)
    report["outcome"] = outcome
    return _finish(report, 1)


def _dispatch(report: dict[str, Any]) -> int:
    body = os.environ.get("COMMENT_BODY", "")
    author = (os.environ.get("COMMENT_AUTHOR") or "").strip().lstrip("@")
    report["author"] = author
    command_line = first_line(body)

    claim_match = CLAIM_LINE_RE.match(command_line)
    release_match = RELEASE_LINE_RE.match(command_line)
    renew = parse_renew(command_line)
    if claim_match:
        report["command"] = "claim"
        report["worker_id"] = claim_match.group(1)
    elif release_match:
        report["command"] = "release"
        report["worker_id"] = release_match.group(1)
    elif renew is not None:
        report["command"] = "renew"
        report["worker_id"] = renew[0]
        report["renew_until"] = renew[1] or ""
    elif command_line.startswith(("/claim", "/release", "/renew")):
        return _failure(
            report,
            f"malformed protocol command {command_line!r}; expected '/claim <worker-id>',"
            " '/renew <worker-id> [until <ISO-8601 UTC>]' or '/release <worker-id>'",
            outcome="malformed",
        )
    else:
        # Ordinary issue chatter: no referee action, and the workflow must not fail
        # for every comment that is not a protocol command.
        report["outcome"] = "ignored"
        report["comment"] = command_line[:200]
        return _finish(report, 0)

    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    repository = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    issue_raw = (os.environ.get("ISSUE_NUMBER") or "").strip()
    problems: list[str] = []
    if not token:
        problems.append("GITHUB_TOKEN is required for the claim referee")
    if not repository or "/" not in repository:
        problems.append("GITHUB_REPOSITORY must be '<owner>/<repo>'")
    if not issue_raw.isdigit():
        problems.append("ISSUE_NUMBER must be a positive integer")
    if not author:
        problems.append("COMMENT_AUTHOR is required for the claim referee")
    if problems:
        for problem in problems:
            report["errors"].append(problem)
        report["outcome"] = "error"
        return _finish(report, 1)

    try:
        manifest = load_manifest()
    except SystemExit as exc:  # load_manifest exits with a human-readable message
        return _failure(report, f"cannot load rosettalean.toml: {exc}")

    owner, _, name = repository.partition("/")
    number = int(issue_raw)
    bots = trusted_claim_bots(manifest)
    trusted = trusted_set(bots)
    report["issue"] = number
    report["label"] = manifest.claim_label
    report["max_active_claims"] = manifest.max_active_claims_per_user
    report["ttl_hours"] = manifest.claim_timeout_hours
    report["trusted_claim_bots"] = bots

    api = (os.environ.get("GITHUB_API_URL") or "https://api.github.com").strip() or "https://api.github.com"
    client = GitHubClient(GitHubConfig(token=token, api=api), retries=2, backoff_seconds=0.5)

    try:
        issue = client.get_issue(owner, name, number)
    except GitHubNotFound:
        return _failure(report, f"issue #{number} does not exist in {owner}/{name}")
    except GitHubError as exc:
        return _failure(report, f"cannot read issue #{number}: {exc}")

    if report["command"] == "claim":
        return _claim(report, client, owner, name, number, issue, author, manifest, trusted)
    if report["command"] == "renew":
        return _renew(report, client, owner, name, number, issue, author, manifest, trusted)
    return _release(report, client, owner, name, number, author, manifest, trusted)


def _claim(
    report: dict[str, Any],
    client: GitHubClient,
    owner: str,
    name: str,
    number: int,
    issue: Issue,
    author: str,
    manifest: Any,
    trusted: set[str],
) -> int:
    if issue.state != "open":
        return _failure(report, f"issue #{number} is {issue.state}; only open tasks can be claimed")
    claim_label = manifest.claim_label
    try:
        comments = list_comments(client, owner, name, number)
    except GitHubError as exc:
        return _failure(report, f"cannot read issue comments: {exc}")
    report["checked"] = report.get("checked", 0) + 1
    report["ignored_forged_leases"] = forged_lease_count(comments, trusted)

    now = utc_now()
    lease = latest_lease(comments, trusted)
    if lease is not None:
        login, until, _comment = lease
        if until > now and login.casefold() == author.casefold():
            # Idempotency: the webhook may be delivered twice, or the worker may
            # re-run /claim. The lease is already ours; reconcile the label only.
            if claim_label not in issue.labels:
                try:
                    client.add_labels(owner, name, number, [claim_label])
                except GitHubError as exc:
                    return _failure(report, f"cannot re-add the {claim_label!r} label: {exc}")
            report["outcome"] = "already_claimed"
            report["lease_until"] = iso(until)
            print(f"@#{number} already leased to @{login} until {iso(until)}; nothing to do")
            return _finish(report, 0)
        if until > now and login.casefold() != author.casefold():
            report["outcome"] = "refused_other_lease"
            message = (
                f"/claim-refused @{author}\n\n"
                f"@{author} cannot claim this task: it is leased to @{login} until {iso(until)}.\n\n"
                "Wait for the lease to expire or use /release from the current holder.\n\n"
                f"{BOT_MARKER}"
            )
            try:
                client.create_comment(owner, name, number, message)
            except GitHubError as exc:
                report["errors"].append(f"cannot post the refusal comment: {exc}")
            report["lease_until"] = iso(until)
            return _failure(
                report,
                f"issue #{number} is already leased to @{login} until {iso(until)}",
                outcome="refused_other_lease",
            )

    # Enforce claims.max_active_claims_per_user across every open claimed issue.
    try:
        open_issues = list_claimed_issues(client, owner, name, claim_label)
    except GitHubError as exc:
        return _failure(report, f"cannot list open claimed issues: {exc}")
    active = 0
    for entry in open_issues:
        if not entry.is_open:
            continue
        report["checked"] = report.get("checked", 0) + 1
        try:
            entry_comments = list_comments(client, owner, name, entry.number)
        except GitHubError as exc:
            return _failure(report, f"cannot read comments of issue #{entry.number}: {exc}")
        report["ignored_forged_leases"] += forged_lease_count(entry_comments, trusted)
        entry_lease = latest_lease(entry_comments, trusted)
        if entry_lease is None:
            continue
        login, until, _comment = entry_lease
        if until > now and login.casefold() == author.casefold():
            active += 1
    report["active_leases"] = active

    limit = int(manifest.max_active_claims_per_user)
    if active >= limit:
        report["outcome"] = "refused_limit"
        message = (
            f"/claim-refused @{author}\n\n"
            f"@{author} already holds {active} active claim lease(s); "
            f"the limit is claims.max_active_claims_per_user = {limit}. "
            "Release one of the claimed tasks with /release before claiming another.\n\n"
            f"{BOT_MARKER}"
        )
        try:
            client.create_comment(owner, name, number, message)
        except GitHubError as exc:
            report["errors"].append(f"cannot post the refusal comment: {exc}")
        return _failure(
            report,
            f"@{author} is at the claims.max_active_claims_per_user limit ({limit} active leases);"
            " no lease was granted",
            outcome="refused_limit",
        )

    until = now + timedelta(hours=float(manifest.claim_timeout_hours))
    try:
        client.add_labels(owner, name, number, [claim_label])
    except GitHubError as exc:
        return _failure(report, f"cannot add the {claim_label!r} label: {exc}")
    lease_body = (
        f"/claimed-by @{author} until {iso(until)}\n\n"
        f"Lease granted by the RosettaLean referee bot (spec/claim-protocol.md); "
        f"ttl {manifest.claim_timeout_hours}h.\n\n"
        f"{BOT_MARKER}"
    )
    try:
        client.create_comment(owner, name, number, lease_body)
    except GitHubError as exc:
        return _failure(report, f"cannot post the lease comment: {exc}")
    report["outcome"] = "granted"
    report["lease_until"] = iso(until)
    print(f"granted the {claim_label!r} lease on #{number} to @{author} until {iso(until)}")
    return _finish(report, 0)


def _renew(
    report: dict[str, Any],
    client: GitHubClient,
    owner: str,
    name: str,
    number: int,
    issue: Issue,
    author: str,
    manifest: Any,
    trusted: set[str],
) -> int:
    """Extend the lease of the current holder only (spec/claim-protocol.md §2.4)."""
    claim_label = manifest.claim_label
    ttl_hours = float(manifest.claim_timeout_hours)
    try:
        comments = list_comments(client, owner, name, number)
    except GitHubError as exc:
        return _failure(report, f"cannot read issue comments: {exc}")
    report["checked"] = report.get("checked", 0) + 1
    report["ignored_forged_leases"] = forged_lease_count(comments, trusted)

    now = utc_now()
    lease = latest_lease(comments, trusted)
    if lease is None:
        return _failure(
            report,
            f"issue #{number} has no trusted /claimed-by lease to renew",
            outcome="no_lease",
        )
    login, until, _comment = lease
    if login.casefold() != author.casefold():
        return _failure(
            report,
            f"@{author} does not hold the current lease on issue #{number} (held by @{login});"
            " only the current holder may renew",
            outcome="refused_not_holder",
        )
    if until <= now:
        return _failure(
            report,
            f"the lease for @{author} on issue #{number} already expired at {iso(until)};"
            " use /claim to acquire a new lease",
            outcome="refused_expired",
        )

    # A renewal extends at most to now + [claims].ttl_hours; a requested instant
    # beyond that is clamped so a worker cannot pin the issue forever with /renew.
    new_until = now + timedelta(hours=ttl_hours)
    requested = (report.get("renew_until") or "").strip()
    if requested:
        parsed = parse_iso(requested)
        if parsed is None:
            return _failure(
                report,
                f"/renew carried an unparsable until instant {requested!r}",
                outcome="malformed",
            )
        if parsed <= now:
            return _failure(
                report,
                f"/renew requested an until instant in the past ({iso(parsed)})",
                outcome="malformed",
            )
        new_until = min(parsed, new_until)

    if issue.state != "open":
        return _failure(report, f"issue #{number} is {issue.state}; only open tasks can be renewed")
    if claim_label not in issue.labels:
        # A renewal never drops the label; re-add it when a previous GC/release
        # race removed it while the holder still owned a valid lease.
        try:
            client.add_labels(owner, name, number, [claim_label])
        except GitHubError as exc:
            return _failure(report, f"cannot re-add the {claim_label!r} label: {exc}")

    renew_body = (
        f"/claimed-by @{author} until {iso(new_until)}\n\n"
        f"Lease renewed by the RosettaLean referee bot (spec/claim-protocol.md); "
        f"the same holder keeps the claim for another {ttl_hours}h from now, "
        f"the {claim_label!r} label stays. A renewal never posts a second /claim.\n\n"
        f"{BOT_MARKER}"
    )
    try:
        client.create_comment(owner, name, number, renew_body)
    except GitHubError as exc:
        return _failure(report, f"cannot post the renewal comment: {exc}")
    report["outcome"] = "renewed"
    report["renewed_from"] = iso(until)
    report["lease_until"] = iso(new_until)
    print(f"renewed the lease on #{number} for @{author} until {iso(new_until)}")
    return _finish(report, 0)


def _release(
    report: dict[str, Any],
    client: GitHubClient,
    owner: str,
    name: str,
    number: int,
    author: str,
    manifest: Any,
    trusted: set[str],
) -> int:
    try:
        comments = list_comments(client, owner, name, number)
    except GitHubError as exc:
        return _failure(report, f"cannot read issue comments: {exc}")
    report["checked"] = report.get("checked", 0) + 1
    report["ignored_forged_leases"] = forged_lease_count(comments, trusted)

    now = utc_now()
    lease = latest_lease(comments, trusted)
    if lease is None:
        return _failure(
            report,
            f"issue #{number} has no trusted /claimed-by lease comment to release",
            outcome="no_lease",
        )
    login, until, _comment = lease
    if login.casefold() != author.casefold():
        return _failure(
            report,
            f"@{author} does not hold the current lease on issue #{number} (held by @{login})",
            outcome="refused_not_holder",
        )
    if until <= now:
        return _failure(
            report,
            f"the lease for @{author} on issue #{number} already expired at {iso(until)}",
            outcome="refused_expired",
        )

    claim_label = manifest.claim_label
    try:
        client.remove_label(owner, name, number, claim_label)
    except GitHubError as exc:
        return _failure(report, f"cannot remove the {claim_label!r} label: {exc}")

    worker_id = report.get("worker_id") or author
    released_at = now - timedelta(seconds=60)
    body = (
        f"/release {worker_id}\n\n"
        f"/claimed-by @{login} until {iso(released_at)}\n\n"
        f"@{author} released the claim on this task; the {claim_label!r} label was removed.\n\n"
        f"{BOT_MARKER}"
    )
    try:
        client.create_comment(owner, name, number, body)
    except GitHubError as exc:
        return _failure(report, f"cannot post the release comment: {exc}")
    report["outcome"] = "released"
    report["lease_until"] = iso(until)
    report["active_leases"] = 0
    print(f"released the claim on #{number} held by @{author}; label {claim_label!r} removed")
    return _finish(report, 0)


def main() -> int:
    report: dict[str, Any] = {
        "stage": "claim",
        "mode": "claim",
        "ok": False,
        "command": None,
        "worker_id": "",
        "issue": None,
        "author": "",
        "outcome": "error",
        "checked": 0,
        "active_leases": 0,
        "max_active_claims": None,
        "ttl_hours": None,
        "lease_until": "",
        "renewed_from": "",
        "renew_until": "",
        "ignored_forged_leases": 0,
        "trusted_claim_bots": [],
        "label": "",
        "errors": [],
        "warnings": [],
    }
    try:
        return _dispatch(report)
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 - any crash is a rejection, never a silent pass
        traceback.print_exc()
        report.setdefault("errors", []).append("claim.py crashed; failing closed")
        report["outcome"] = "crashed"
        try:
            return _finish(report, 1)
        except Exception:  # noqa: BLE001 - last resort
            print("::error::claim.py crashed and could not write its report")
            return 1


if __name__ == "__main__":
    sys.exit(main())
