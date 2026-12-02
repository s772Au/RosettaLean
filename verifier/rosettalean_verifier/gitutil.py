"""Thin, dependency-free wrappers around the `git` CLI.

Used for base-blob extraction (statement pinning), repository-wide file listing,
and line blame (attribution). All functions fail soft: a missing git binary or a
non-repository directory produces `None` rather than a crash, so the verifier can
still run on a plain tarball checkout with the relevant stage skipped.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


def git_available() -> bool:
    return shutil.which("git") is not None


def run_git(repo: str | Path, args: list[str], *, timeout: float = 120.0, check: bool = False) -> subprocess.CompletedProcess[str]:
    """Run a git command in *repo* and return the completed process."""
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=check,
    )


def is_git_repo(repo: str | Path) -> bool:
    if not git_available():
        return False
    try:
        result = run_git(repo, ["rev-parse", "--git-dir"], timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def rev_parse(repo: str | Path, rev: str = "HEAD") -> str | None:
    try:
        result = run_git(repo, ["rev-parse", "--verify", rev], timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def merge_base(repo: str | Path, base: str, head: str = "HEAD") -> str | None:
    try:
        result = run_git(repo, ["merge-base", base, head], timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def show_blob(repo: str | Path, rev: str, path: str) -> str | None:
    """Return the utf-8 content of *path* at *rev*, or None when absent."""
    spec = f"{rev}:{path}"
    try:
        result = run_git(repo, ["show", spec], timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def list_files(repo: str | Path, rev: str = "HEAD") -> list[str]:
    try:
        result = run_git(repo, ["ls-tree", "-r", "--name-only", rev], timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    return [line for line in result.stdout.splitlines() if line]


def diff_files(repo: str | Path, base: str, head: str = "HEAD") -> str:
    """Return unified diff text between two revisions (no rename/colour noise)."""
    try:
        result = run_git(
            repo,
            ["diff", "--no-color", "--no-ext-diff", "--find-renames", base, head],
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout


@dataclass(frozen=True)
class BlameEntry:
    sha: str
    author: str
    email: str
    timestamp: int
    summary: str


_HEADER_RE = re.compile(r"^(?:\^?[0-9a-f]{7,64})\s+(\d+)\s+(\d+)\s+(\d+)$")


def blame(repo: str | Path, path: str, *, rev: str = "HEAD", timeout: float = 120.0) -> dict[int, BlameEntry]:
    """Return a mapping final-line-number -> blame entry for *path* at *rev*."""
    try:
        result = run_git(repo, ["blame", "--line-porcelain", rev, "--", path], timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return {}
    if result.returncode != 0:
        return {}

    entries: dict[int, BlameEntry] = {}
    sha = ""
    author = ""
    email = ""
    timestamp = 0
    summary = ""
    final_line = 0
    count = 0

    for raw in result.stdout.splitlines():
        match = _HEADER_RE.match(raw)
        if match:
            sha = raw.split(" ", 1)[0].lstrip("^")
            final_line = int(match.group(2))
            count = max(1, int(match.group(3)))
            author, email, timestamp, summary = "", "", 0, ""
            continue
        if raw.startswith("author "):
            author = raw[len("author "):]
        elif raw.startswith("author-mail "):
            email = raw[len("author-mail "):].strip("<>")
        elif raw.startswith("author-time "):
            try:
                timestamp = int(raw[len("author-time "):])
            except ValueError:
                timestamp = 0
        elif raw.startswith("summary "):
            summary = raw[len("summary "):]
        elif raw.startswith("\t"):
            entry = BlameEntry(sha=sha, author=author, email=email, timestamp=timestamp, summary=summary)
            for offset in range(count):
                entries[final_line + offset] = entry

    return entries
