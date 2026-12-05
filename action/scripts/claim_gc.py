"""Contract v1.0 mode `claim-gc`: garbage-collect stale referee-bot leases.

Run on a schedule (or workflow_dispatch). Every open issue carrying the claimed
label is inspected; the newest **trusted** lease comment on its timeline decides
ownership:

* a well-formed `/claimed-by @login until <ISO8601>` comment is expired when the
  `until` instant has passed, or when the comment itself is older than
  `[claims].ttl_hours` (a lease may never outlive its TTL);
* a malformed lease (a trusted `/claimed-by` comment whose `until` cannot be
  parsed) is expired from the comment timestamp once it is older than the TTL,
  so a broken lease can never pin an issue forever.

Only comments authored by a login in `[claims].trusted_claim_bots` (default
`["github-actions[bot]"]`) are leases. A `/claimed-by` comment written by any
other account is forged and is ignored: it can neither extend an expired lease
nor pin an issue forever, and a forged-only timeline is reported as "no trusted
lease" instead of being expired underneath the attacker.

An expired issue gets the claimed label removed and a `/release` comment posted
with the expired history and an explanation. The run is idempotent: labels are
only removed when they are present, and the counts of checked/expired issues are
written to `claim-gc.json` for the summary step.
"""

from __future__ import annotations

import os
import re
import sys
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any

from rosettalean_worker.config import GitHubConfig
from rosettalean_worker.github import GitHubClient, GitHubError, Issue, IssueComment

from common import load_manifest, summary, write_json

DEFAULT_TRUSTED_CLAIM_BOTS = ["github-actions[bot]"]
# The worker GitHubClient pages until a short page when the limit is very large;
# a hard-coded item cap here would silently skip claimed issues on busy repos.
UNBOUNDED = sys.maxsize
LEASE_RE = re.compile(
    r"^/claimed-by @([A-Za-z0-9_.-]+) until ([0-9T:\-+Z.]+)\s*$",
    re.MULTILINE,
)
MALFORMED_LEASE_RE = re.compile(
    r"^/claimed-by(?:\s+@([A-Za-z0-9_.-]+))?(?:\s+until\s+.*)?$",
    re.MULTILINE,
)
BOT_MARKER = "<!-- rosettalean referee bot: claim-gc -->"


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


def trusted_claim_bots(manifest: Any) -> list[str]:
    """The `[claims].trusted_claim_bots` allow-list (default `github-actions[bot]`).

    Read straight off `manifest.raw` so claim.py and claim_gc.py agree on the
    same protocol contract; an empty allow-list falls back to the default so a
    misconfiguration can never trust every commenter.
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


def is_trusted_author(comment: IssueComment, trusted: set[str]) -> bool:
    author = (getattr(comment, "author", "") or "").strip().casefold()
    return author in trusted


def forged_lease_count(comments: list[IssueComment], trusted: set[str]) -> int:
    """Count `/claimed-by` comments by untrusted authors (forged leases)."""
    count = 0
    for comment in comments:
        if is_trusted_author(comment, trusted):
            continue
        body = comment.body or ""
        if LEASE_RE.search(body) is not None or MALFORMED_LEASE_RE.search(body) is not None:
            count += 1
    return count


class Lease:
    """The newest leaf of the lease timeline for one issue."""

    def __init__(
        self,
        *,
        comment_id: int,
        login: str,
        until: datetime | None,
        created_at: datetime | None,
        malformed: bool,
    ) -> None:
        self.comment_id = comment_id
        self.login = login
        self.until = until
        self.created_at = created_at
        self.malformed = malformed


def _created_at(comment: IssueComment) -> datetime | None:
    return parse_iso(comment.created_at or "")


def latest_lease(comments: list[IssueComment], trusted: set[str]) -> Lease | None:
    """Newest trusted lease comment by comment id, well-formed or malformed."""
    latest: Lease | None = None
    for comment in comments:
        if not is_trusted_author(comment, trusted):
            continue
        body = comment.body or ""
        match = LEASE_RE.search(body)
        if match is not None:
            until = parse_iso(match.group(2))
            if until is not None:
                candidate = Lease(
                    comment_id=comment.id,
                    login=match.group(1),
                    until=until,
                    created_at=_created_at(comment),
                    malformed=False,
                )
                if latest is None or comment.id > latest.comment_id:
                    latest = candidate
                continue
        malformed_match = MALFORMED_LEASE_RE.search(body)
        if malformed_match is not None:
            candidate = Lease(
                comment_id=comment.id,
                login=malformed_match.group(1) or "unknown",
                until=None,
                created_at=_created_at(comment),
                malformed=True,
            )
            if latest is None or comment.id > latest.comment_id:
                latest = candidate
    return latest


def expiry(lease: Lease, ttl_hours: float, now: datetime) -> tuple[bool, str]:
    """Return (should_expire, human readable reason) for the newest lease."""
    ttl = timedelta(hours=float(ttl_hours))
    reasons: list[str] = []
    if lease.until is not None and lease.until <= now:
        reasons.append(f"lease expired at {iso(lease.until)}")
    if lease.created_at is not None and lease.created_at + ttl <= now:
        reasons.append(
            f"lease comment is older than the {ttl_hours}h TTL "
            f"(posted {iso(lease.created_at)})"
        )
    if reasons:
        if lease.malformed:
            reasons.append("the lease comment was malformed (no parsable until)")
        return True, "; ".join(reasons)
    if lease.malformed:
        # Malformed lease that is not old enough to expire yet: keep, but the
        # report warns so an operator can repair the timeline.
        return False, "malformed lease is still younger than the TTL; kept"
    return False, f"lease valid until {iso(lease.until)}" if lease.until else "lease kept"


def _expire_issue(
    report: dict[str, Any],
    client: GitHubClient,
    owner: str,
    name: str,
    issue: Issue,
    lease: Lease,
    reason: str,
    claim_label: str,
) -> None:
    try:
        client.remove_label(owner, name, issue.number, claim_label)
    except GitHubError as exc:
        report["errors"].append(f"cannot remove the {claim_label!r} label from #{issue.number}: {exc}")
        return
    released_at = utc_now() - timedelta(seconds=60)
    body = (
        "/release referee-bot\n\n"
        f"/claimed-by @{lease.login} until {iso(released_at)}\n\n"
        f"Lease expired: {reason}. The {claim_label!r} label was removed, "
        "so the task is free to be claimed again with /claim.\n\n"
        f"{BOT_MARKER}"
    )
    try:
        client.create_comment(owner, name, issue.number, body)
    except GitHubError as exc:
        report["errors"].append(f"cannot post the expiry comment on #{issue.number}: {exc}")
        return
    report["expired"] += 1
    report["details"].append(
        {
            "issue": issue.number,
            "login": lease.login,
            "until": iso(lease.until) if lease.until else None,
            "created_at": iso(lease.created_at) if lease.created_at else None,
            "malformed": lease.malformed,
            "reason": reason,
            "action": "label_removed",
        }
    )
    print(f"expired lease on #{issue.number} (holder @{lease.login}): {reason}")


def _cleanup_closed_issues(
    report: dict[str, Any],
    client: GitHubClient,
    owner: str,
    name: str,
    claim_label: str,
    open_label: str,
) -> None:
    """Remove stale claim/open labels left on closed issues."""
    try:
        closed_claimed = client.list_issues(owner, name, state="closed", labels=[claim_label], limit=UNBOUNDED)
    except GitHubError as exc:
        report["errors"].append(f"cannot list closed claimed issues: {exc}")
        return
    closed_by_number: dict[int, Issue] = {issue.number: issue for issue in closed_claimed}
    report["checked"] += len(closed_claimed)
    if open_label and open_label != claim_label:
        try:
            closed_open = client.list_issues(owner, name, state="closed", labels=[open_label], limit=UNBOUNDED)
        except GitHubError as exc:
            report["warnings"].append(f"cannot list closed {open_label!r} issues: {exc}")
        else:
            for issue in closed_open:
                closed_by_number.setdefault(issue.number, issue)
    for number in sorted(closed_by_number):
        issue = closed_by_number[number]
        removed: list[str] = []
        for label in (claim_label, open_label):
            if not label or label not in issue.labels or label in removed:
                continue
            try:
                client.remove_label(owner, name, issue.number, label)
                removed.append(label)
            except GitHubError as exc:
                report["errors"].append(f"cannot remove the {label!r} label from closed #{issue.number}: {exc}")
        if removed:
            report["closed_cleaned"] += 1
            report["details"].append(
                {
                    "issue": issue.number,
                    "state": "closed",
                    "removed_labels": removed,
                    "reason": "issue is closed",
                    "action": "closed_label_removed",
                }
            )
            print(f"removed stale label(s) {', '.join(removed)} from closed #{issue.number}")


def _finish(report: dict[str, Any]) -> int:
    path = write_json("claim-gc.json", report)
    lines = [
        "### RosettaLean claim garbage collection",
        "",
        f"* claimed issues checked: {report['checked']}",
        f"* expired and released: {report['expired']}",
        f"* closed issues cleaned: {report.get('closed_cleaned', 0)}",
        f"* still active: {report['kept']}",
        f"* TTL: {report['ttl_hours']}h",
        f"* trusted lease bots: {', '.join(report.get('trusted_claim_bots') or []) or '(none)'}",
    ]
    if report.get("ignored_forged_leases"):
        lines.append(f"* forged /claimed-by comments ignored: {report['ignored_forged_leases']}")
    for detail in report["details"]:
        if detail.get("action") == "label_removed":
            lines.append(f"* #{detail['issue']}: released @{detail['login']} ({detail['reason']})")
        elif detail.get("action") == "closed_label_removed":
            removed = ", ".join(detail.get("removed_labels") or [])
            lines.append(f"* #{detail['issue']}: cleaned stale label(s) [{removed}] from closed issue")
        else:
            lines.append(f"* #{detail['issue']}: kept lease for @{detail['login']} ({detail['reason']})")
    for warning in report["warnings"]:
        lines.append(f"* warning: {warning}")
    for message in report["errors"]:
        lines.append(f"* error: {message}")
    lines.append("")
    lines.append(f"* report: {path}")
    summary("\n".join(lines))
    for message in report["errors"]:
        print(f"::error::{message}")
    print(
        f"claim-gc checked {report['checked']} issue(s), expired {report['expired']},"
        f" cleaned {report.get('closed_cleaned', 0)} closed, kept {report['kept']}"
    )
    return 0 if not report["errors"] else 1


def main() -> int:
    report: dict[str, Any] = {
        "stage": "claim_gc",
        "mode": "claim-gc",
        "ok": False,
        "checked": 0,
        "expired": 0,
        "closed_cleaned": 0,
        "kept": 0,
        "ttl_hours": None,
        "label": "",
        "trusted_claim_bots": [],
        "ignored_forged_leases": 0,
        "details": [],
        "warnings": [],
        "errors": [],
    }
    try:
        token = (os.environ.get("GITHUB_TOKEN") or "").strip()
        repository = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
        problems: list[str] = []
        if not token:
            problems.append("GITHUB_TOKEN is required for claim-gc")
        if not repository or "/" not in repository:
            problems.append("GITHUB_REPOSITORY must be '<owner>/<repo>'")
        if problems:
            report["errors"].extend(problems)
            return _finish(report)
        try:
            manifest = load_manifest()
        except SystemExit as exc:
            report["errors"].append(f"cannot load rosettalean.toml: {exc}")
            return _finish(report)

        claim_label = manifest.claim_label
        open_label = manifest.open_label
        ttl_hours = float(manifest.claim_timeout_hours)
        bots = trusted_claim_bots(manifest)
        trusted = trusted_set(bots)
        report["label"] = claim_label
        report["ttl_hours"] = ttl_hours
        report["trusted_claim_bots"] = bots
        owner, _, name = repository.partition("/")
        api = (os.environ.get("GITHUB_API_URL") or "https://api.github.com").strip() or "https://api.github.com"
        client = GitHubClient(GitHubConfig(token=token, api=api), retries=2, backoff_seconds=0.5)

        try:
            issues = client.list_open_issues(owner, name, labels=[claim_label], limit=UNBOUNDED)
        except GitHubError as exc:
            report["errors"].append(f"cannot list open claimed issues: {exc}")
            return _finish(report)

        report["checked"] = len(issues)
        now = utc_now()
        for issue in issues:
            try:
                comments = client.list_comments(owner, name, issue.number, limit=UNBOUNDED)
            except GitHubError as exc:
                report["errors"].append(f"cannot read comments of #{issue.number}: {exc}")
                continue
            forged = forged_lease_count(comments, trusted)
            report["ignored_forged_leases"] += forged
            lease = latest_lease(comments, trusted)
            if lease is None:
                detail = "no trusted /claimed-by lease comment"
                if forged:
                    detail += f"; {forged} forged /claimed-by comment(s) ignored"
                report["warnings"].append(
                    f"#{issue.number} has the {claim_label!r} label but {detail};"
                    " left untouched for manual review"
                )
                report["kept"] += 1
                continue
            should_expire, reason = expiry(lease, ttl_hours, now)
            if forged:
                reason += f"; {forged} forged /claimed-by comment(s) ignored"
            if should_expire:
                _expire_issue(report, client, owner, name, issue, lease, reason, claim_label)
            else:
                report["kept"] += 1
                report["details"].append(
                    {
                        "issue": issue.number,
                        "login": lease.login,
                        "until": iso(lease.until) if lease.until else None,
                        "created_at": iso(lease.created_at) if lease.created_at else None,
                        "malformed": lease.malformed,
                        "reason": reason,
                        "action": "kept",
                    }
                )
        _cleanup_closed_issues(report, client, owner, name, claim_label, open_label)
        report["ok"] = not report["errors"]
        return _finish(report)
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 - any crash is a failed GC run
        traceback.print_exc()
        report["errors"].append("claim_gc.py crashed; failing closed")
        try:
            return _finish(report)
        except Exception:  # noqa: BLE001
            print("::error::claim_gc.py crashed and could not write its report")
            return 1


if __name__ == "__main__":
    sys.exit(main())
