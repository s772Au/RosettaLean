"""Post or update the attribution preview comment on the pull request."""

from __future__ import annotations

import os
import sys

from rosettalean_worker.config import GitHubConfig
from rosettalean_worker.github import GitHubClient, GitHubError

from common import REPORT_DIR, read_json, summary

MARKER = "<!-- rosettalean:attribution-preview -->"


def _footer() -> str:
    stages: list[str] = []
    for name, label in (
        ("static-admission.json", "static admission"),
        ("kernel.json", "kernel check"),
    ):
        payload = read_json(name)
        if payload is None:
            stages.append(f"* {label}: not run")
            continue
        if payload.get("skipped"):
            stages.append(f"* {label}: skipped")
        elif payload.get("ok"):
            stages.append(f"* {label}: passed")
        else:
            stages.append(f"* {label}: FAILED")
    return "<sub>\n\n" + "\n".join(stages) + "\n\n<sub>RosettaLean verification</sub></sub>"


def main() -> int:
    token = os.environ.get("TOKEN", "")
    repository = os.environ.get("REPOSITORY", "")
    number_raw = os.environ.get("PR_NUMBER", "")
    mode = os.environ.get("MODE", "best-effort").strip().lower()
    preview_path = REPORT_DIR / "preview.md"
    if not preview_path.is_file():
        print("no attribution preview to post")
        return 0
    body = MARKER + "\n" + preview_path.read_text(encoding="utf-8").rstrip() + "\n\n" + _footer()
    if not token or not repository or not number_raw:
        message = "missing token/repository/PR number for the attribution comment"
        if mode == "post":
            print(f"error: {message}", file=sys.stderr)
            return 1
        print(f"warning: {message} (best-effort mode)")
        return 0
    owner, _, name = repository.partition("/")
    number = int(number_raw)
    api = (
        os.environ.get("GITHUB_API_URL")
        or os.environ.get("GITHUB_API")
        or "https://api.github.com"
    ).strip() or "https://api.github.com"
    client = GitHubClient(GitHubConfig(token=token, api=api))
    try:
        comments = client.list_comments(owner, name, number)
    except GitHubError as exc:
        print(f"warning: cannot list comments: {exc}", file=sys.stderr)
        return 0 if mode != "post" else 1
    existing = None
    for comment in comments:
        if comment.body.startswith(MARKER):
            existing = comment
    try:
        if existing is not None:
            client.update_comment(owner, name, existing.id, body)
            print(f"updated attribution preview comment #{existing.id}")
        else:
            created = client.create_comment(owner, name, number, body)
            print(f"created attribution preview comment #{created.id}")
    except GitHubError as exc:
        print(f"warning: cannot post attribution comment: {exc}", file=sys.stderr)
        return 0 if mode != "post" else 1
    summary("### RosettaLean attribution comment\n\nPosted the proof attribution preview on the pull request.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
