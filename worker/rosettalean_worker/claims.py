"""The `/claim` lock protocol (see spec/claim-protocol.md).

Two coordination modes are supported:

* **bot lease** - a referee bot comments `/claimed-by @login until ISO8601`; the
  latest non-expired lease owns the issue;
* **deterministic fallback** - without a bot the owner is the earliest `/claim`
  comment after the last `/release`, with the lease ending
  `claim_timeout_hours` after that comment.

A worker never starts inference before the claim is confirmed, so two workers
racing on the same issue converge on one winner without a central server.
"""

from __future__ import annotations

import hashlib
import platform
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

from .github import GitHubClient, IssueComment

LEASE_RE = re.compile(r"^/claimed-by @([A-Za-z0-9_.-]+) until ([0-9T:\-+Z.]+)\s*$", re.MULTILINE)
DEFAULT_TRUSTED_CLAIM_BOTS = ("github-actions[bot]",)
CLAIM_LINE_RE = re.compile(r"^/claim(?:\s|$)")
RELEASE_LINE_RE = re.compile(r"^/release(?:\s|$)")


class ClaimError(RuntimeError):
    """Raised when the claim protocol cannot complete."""


@dataclass(frozen=True)
class ClaimGranted:
    issue_number: int
    worker_id: str
    lease_until: datetime
    mode: str
    comment_id: int

    @property
    def granted(self) -> bool:
        return True


@dataclass(frozen=True)
class ClaimLost:
    issue_number: int
    worker_id: str
    competitor: str
    reason: str

    @property
    def granted(self) -> bool:
        return False


@dataclass(frozen=True)
class ClaimTimeout:
    issue_number: int
    worker_id: str

    @property
    def granted(self) -> bool:
        return False


ClaimOutcome = ClaimGranted | ClaimLost | ClaimTimeout


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def default_worker_id(login: str) -> str:
    fingerprint = f"{login.casefold()}|{platform.node()}|rosettalean"
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:12]


def _parse_iso(value: str) -> datetime | None:
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _comment_time(comment: IssueComment) -> datetime:
    parsed = _parse_iso(comment.created_at)
    return parsed or datetime.now(timezone.utc)


class ClaimCoordinator:
    """Implements the claim/renew/release state machine for one issue."""

    def __init__(
        self,
        client: GitHubClient,
        *,
        owner: str,
        repo: str,
        login: str,
        worker_id: str | None = None,
        claim_label: str = "claimed",
        poll_interval_seconds: float = 30.0,
        poll_timeout_seconds: float = 900.0,
        claim_timeout_hours: float = 2.0,
        bot_grace_polls: int = 2,
        trusted_claim_bots: Iterable[str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self.client = client
        self.owner = owner
        self.repo = repo
        self.login = login
        self.worker_id = worker_id or default_worker_id(login)
        self.claim_label = claim_label
        self.poll_interval = max(0.0, float(poll_interval_seconds))
        self.poll_timeout = max(0.0, float(poll_timeout_seconds))
        self.claim_timeout = timedelta(hours=float(claim_timeout_hours))
        self._grace_polls = max(0, int(bot_grace_polls))
        bots = trusted_claim_bots if trusted_claim_bots is not None else DEFAULT_TRUSTED_CLAIM_BOTS
        self.trusted_claim_bots = frozenset(str(bot).casefold() for bot in bots if str(bot).strip())
        self._sleep = sleep
        self._now = now

    # -- protocol ----------------------------------------------------------
    def claim(self, issue_number: int) -> ClaimOutcome:
        """Announce and confirm the lock for *issue_number*."""
        comment = self._post_claim(issue_number)
        deadline = self._now() + timedelta(seconds=self.poll_timeout)
        polls = 0
        while True:
            outcome = self._evaluate(
                issue_number,
                comment.id,
                allow_fallback=polls >= self._grace_polls,
            )
            if outcome is not None:
                return outcome
            if self._now() >= deadline:
                return ClaimTimeout(issue_number=issue_number, worker_id=self.worker_id)
            polls += 1
            self._sleep(self.poll_interval)

    def release(self, issue_number: int, *, note: str = "") -> None:
        body = f"/release {self.worker_id}"
        if note:
            body += f"\n\n{note}"
        self.client.create_comment(self.owner, self.repo, issue_number, body)

    def renew(self, issue_number: int) -> ClaimGranted | ClaimLost:
        """Extend the lease without posting a second /claim comment.

        The red-team report caught a duplicate-claim bug: renew() posted /renew and
        then called claim(), which announced a *new* /claim every time. Besides
        spamming the issue, that made the FCFS tie-break treat the renewal as a
        fresh claim and could lose ownership to a competitor.
        """
        self.client.create_comment(
            self.owner,
            self.repo,
            issue_number,
            f"/renew {self.worker_id}\n\n<!-- lease renewal -->",
        )
        deadline = self._now() + timedelta(seconds=self.poll_timeout)
        polls = 0
        while True:
            comments = self.client.list_comments(self.owner, self.repo, issue_number)
            outcome = self._evaluate_comments(
                issue_number, comments, self._now(), None, allow_fallback=polls >= self._grace_polls
            )
            if isinstance(outcome, ClaimGranted):
                return outcome
            if isinstance(outcome, ClaimLost):
                return outcome
            if self._now() >= deadline:
                return ClaimLost(
                    issue_number=issue_number,
                    worker_id=self.worker_id,
                    competitor="(lease renewal timed out)",
                    reason="could not confirm the renewed lease before the poll timeout",
                )
            polls += 1
            self._sleep(self.poll_interval)

    def announce_done(self, issue_number: int, pr_number: int, summary: str = "") -> None:
        body = f"/done {pr_number} {self.worker_id}"
        if summary:
            body += f"\n\n{summary}"
        self.client.create_comment(self.owner, self.repo, issue_number, body)

    def _post_claim(self, issue_number: int) -> IssueComment:
        body = (
            f"/claim {self.worker_id}\n\n"
            f"<!-- rosettalean worker={self.worker_id} login=@{self.login} "
            f"protocol=1.0 -->\n"
            "Claiming this task under the RosettaLean claim protocol."
        )
        return self.client.create_comment(self.owner, self.repo, issue_number, body)

    # -- evaluation --------------------------------------------------------
    def _evaluate(
        self,
        issue_number: int,
        our_comment_id: int,
        *,
        allow_fallback: bool = True,
    ) -> ClaimGranted | ClaimLost | None:
        comments = self.client.list_comments(self.owner, self.repo, issue_number)
        if not any(comment.id == our_comment_id for comment in comments):
            return None
        return self._evaluate_comments(
            issue_number,
            comments,
            self._now(),
            our_comment_id,
            allow_fallback=allow_fallback,
        )

    def _evaluate_comments(
        self,
        issue_number: int,
        comments: list[IssueComment],
        now: datetime,
        our_comment_id: int | None,
        *,
        allow_fallback: bool = True,
    ) -> ClaimGranted | ClaimLost | None:
        lease = self._latest_bot_lease(comments, trusted_bots=self.trusted_claim_bots)
        # A forged /claimed-by from an untrusted account is not evidence that a
        # referee bot exists and must not trigger the grace-period wait either.
        bot_present = any(
            LEASE_RE.search(comment.body)
            and (comment.author or "").casefold() in self.trusted_claim_bots
            for comment in comments
        )
        if lease is not None:
            lease_login, lease_until = lease
            if lease_until <= now:
                pass  # expired lease: fall through to deterministic mode
            elif lease_login.casefold() == self.login.casefold():
                return ClaimGranted(
                    issue_number=issue_number,
                    worker_id=self.worker_id,
                    lease_until=lease_until,
                    mode="bot",
                    comment_id=our_comment_id,
                )
            else:
                return ClaimLost(
                    issue_number=issue_number,
                    worker_id=self.worker_id,
                    competitor=lease_login,
                    reason="another worker holds a valid bot lease",
                )

        active_claims = self._active_claims(comments, now=now, claim_timeout=self.claim_timeout)
        if not active_claims:
            return None
        if bot_present and not allow_fallback:
            # A referee bot exists but has not spoken yet: wait one or two polls
            # before falling back to the deterministic rule, otherwise two
            # workers can both believe they won while the bot is about to answer.
            return None
        earliest = min(active_claims, key=lambda comment: (_comment_time(comment), comment.id))
        if earliest.author.casefold() == self.login.casefold():
            lease_until = _comment_time(earliest) + self.claim_timeout
            if lease_until > now:
                return ClaimGranted(
                    issue_number=issue_number,
                    worker_id=self.worker_id,
                    lease_until=lease_until,
                    mode="fcfs",
                    comment_id=earliest.id,
                )
            return ClaimLost(
                issue_number=issue_number,
                worker_id=self.worker_id,
                competitor="(expired)",
                reason="deterministic lease expired before the claim was confirmed",
            )
        return ClaimLost(
            issue_number=issue_number,
            worker_id=self.worker_id,
            competitor=earliest.author or "unknown",
            reason="an earlier /claim comment owns this issue",
        )

    @staticmethod
    def _latest_bot_lease(
        comments: list[IssueComment],
        *,
        trusted_bots: Iterable[str] | None = None,
    ) -> tuple[str, datetime] | None:
        """Return the newest *trusted* lease comment, ordered by comment id.

        A release or expiry is expressed as a *newer* comment carrying a past
        expiry, so ordering by comment id is what makes revocation work. Leases
        authored by anyone outside `trusted_claim_bots` are ignored entirely: an
        attacker can otherwise forge a lease granting themselves the issue.
        """
        trusted = frozenset(
            str(bot).casefold()
            for bot in (trusted_bots if trusted_bots is not None else DEFAULT_TRUSTED_CLAIM_BOTS)
        )
        latest: tuple[str, datetime] | None = None
        latest_id = -1
        for comment in comments:
            if (comment.author or "").casefold() not in trusted:
                continue
            match = LEASE_RE.search(comment.body)
            if match is None:
                continue
            until = _parse_iso(match.group(2))
            if until is None:
                continue
            if comment.id > latest_id:
                latest = (match.group(1), until)
                latest_id = comment.id
        return latest

    @staticmethod
    def _active_claims(
        comments: list[IssueComment],
        *,
        now: datetime | None = None,
        claim_timeout: timedelta | None = None,
    ) -> list[IssueComment]:
        """Claims that are still live: after the last release and not expired.

        Ordering uses the (timestamp, comment id) tuple so a /release posted in the
        same second as a competitor's /claim still revokes the older claim (the
        red-team report found the previous `>= last_release` comparison let a
        same-second claim survive a release). Claims older than the lease TTL are
        dropped, which fixes the 72h-expired-claim deadlock where a dead worker's
        claim permanently blocked the issue.
        """
        current = now or utc_now()
        timeout = claim_timeout or timedelta(hours=2)
        releases: list[tuple[str, tuple[datetime, int]]] = []
        for comment in comments:
            if RELEASE_LINE_RE.match(comment.first_line()):
                releases.append(((comment.author or "").casefold(), (_comment_time(comment), comment.id)))
        active: list[IssueComment] = []
        for comment in comments:
            if not CLAIM_LINE_RE.match(comment.first_line()):
                continue
            comment_key = (_comment_time(comment), comment.id)
            author = (comment.author or "").casefold()
            # A /release only revokes the releaser's own claim: a passer-by must
            # not be able to clear someone else's lock in deterministic mode.
            holder_releases = [key for release_author, key in releases if release_author == author]
            if holder_releases and comment_key <= max(holder_releases):
                continue
            if current - _comment_time(comment) > timeout:
                continue  # stale claim from a dead worker: no deadlock
            active.append(comment)
        return active


__all__ = [
    "ClaimCoordinator",
    "ClaimError",
    "ClaimGranted",
    "ClaimLost",
    "ClaimOutcome",
    "ClaimTimeout",
    "default_worker_id",
]
